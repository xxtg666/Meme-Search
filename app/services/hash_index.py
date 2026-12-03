"""In-memory perceptual hash index and `similar_pairs` computation (sections 15.5 & 16.6)."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import NamedTuple

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.services import image_proc

SIMILAR_MAX_DISTANCE = 12
SEARCH_DEFAULT_LIMIT = 50
_INSERT_BATCH_SIZE = 500


class HashMatch(NamedTuple):
    """Per-meme perceptual hash search match (supports both tuple unpacking and `.meme_id`/`.distance`)."""

    meme_id: int
    distance: int


@dataclass(slots=True)
class IndexedAsset:
    asset_id: int
    meme_id: int
    phash: str
    dhash: str
    phash_int: int
    dhash_int: int
    sort_order: int = 0


def _parse_hex64(value: str) -> int:
    s = value.strip().lower()
    if len(s) != 16:
        raise ValueError(f"感知哈希必须为 16 位十六进制字符串，实际为: {value!r}")
    return int(s, 16)


@contextmanager
def _use_session(session: Session | None) -> Iterator[Session]:
    if session is not None:
        yield session
        return
    from app.database import session_scope

    with session_scope() as managed:
        yield managed


class HashIndex:
    """Thread-safe in-memory perceptual hash index backed by SQLite `meme_assets` and `similar_pairs`."""

    def __init__(self, *, bind_current_db: bool = False) -> None:
        self._lock = threading.RLock()
        self._assets: dict[int, IndexedAsset] = {}
        self._by_meme: dict[int, set[int]] = {}
        self._bind_current_db = bind_current_db
        self._db_key: str | None = None
        self._observed_db_sig: tuple[int, int] = (0, 0)

    def _resolve_db_key_unlocked(self, session: Session | None = None) -> tuple[str, bool]:
        """Return `(db_key, can_query)` normalized to resolved path for both `session` and `paths().db_path`."""
        if session is not None:
            bind = session.get_bind()
            url = getattr(bind, "url", None)
            if url is not None:
                db_file = getattr(url, "database", None)
                if db_file and db_file != ":memory:":
                    p = Path(db_file).resolve()
                    return str(p), p.is_file()
                return str(url), True
            return f"session:{id(bind)}", True
        from app.settings import paths

        cur_db = paths().db_path.resolve()
        return str(cur_db), cur_db.is_file()

    def _peek_db_sig_unlocked(self, session: Session | None = None) -> tuple[int, int] | None:
        from sqlalchemy.exc import OperationalError

        from app.models import MemeAsset

        _, can_query = self._resolve_db_key_unlocked(session)
        if not can_query:
            return (0, 0)
        try:
            with _use_session(session) as db:
                row = db.execute(
                    select(
                        func.count(MemeAsset.id),
                        func.coalesce(func.max(MemeAsset.id), 0),
                    ).where(
                        MemeAsset.phash.is_not(None),
                        MemeAsset.dhash.is_not(None),
                    )
                ).one()
                return (int(row[0] or 0), int(row[1] or 0))
        except OperationalError:
            return None

    def _sync_db_context_unlocked(self, session: Session | None = None) -> None:
        if not self._bind_current_db:
            return
        cur_key, can_query = self._resolve_db_key_unlocked(session)
        if self._db_key != cur_key:
            self._assets.clear()
            self._by_meme.clear()
            self._db_key = cur_key
            self._observed_db_sig = (0, 0)
            if can_query:
                self._load_unlocked(session=session)
            return

        if can_query:
            sig = self._peek_db_sig_unlocked(session=session)
            if sig is not None:
                if sig != self._observed_db_sig and sig[0] > len(self._assets):
                    # Fallback reload when DB gained hashed assets without going through hash_index
                    # (e.g. migration backfill or direct SQL/ORM inserts).
                    self._load_unlocked(session=session)
                else:
                    self._observed_db_sig = sig

    def _load_unlocked(self, session: Session | None = None) -> int:
        from sqlalchemy.exc import OperationalError

        from app.models import MemeAsset

        if self._bind_current_db:
            cur_key, can_query = self._resolve_db_key_unlocked(session)
            self._db_key = cur_key
            if not can_query:
                self._assets.clear()
                self._by_meme.clear()
                self._observed_db_sig = (0, 0)
                return 0

        try:
            with _use_session(session) as db:
                rows = db.execute(
                    select(
                        MemeAsset.id,
                        MemeAsset.meme_id,
                        MemeAsset.phash,
                        MemeAsset.dhash,
                        MemeAsset.sort_order,
                    ).where(
                        MemeAsset.phash.is_not(None),
                        MemeAsset.dhash.is_not(None),
                    )
                ).all()
        except OperationalError:
            self._assets.clear()
            self._by_meme.clear()
            self._observed_db_sig = (0, 0)
            return 0

        self._assets.clear()
        self._by_meme.clear()
        max_aid = 0
        for asset_id, meme_id, phash, dhash, sort_order in rows:
            if not phash or not dhash:
                continue
            try:
                p_int = _parse_hex64(phash)
                d_int = _parse_hex64(dhash)
            except ValueError:
                continue
            aid = int(asset_id)
            mid = int(meme_id)
            if aid > max_aid:
                max_aid = aid
            self._assets[aid] = IndexedAsset(
                asset_id=aid,
                meme_id=mid,
                phash=phash.lower(),
                dhash=dhash.lower(),
                phash_int=p_int,
                dhash_int=d_int,
                sort_order=int(sort_order or 0),
            )
            self._by_meme.setdefault(mid, set()).add(aid)
        self._observed_db_sig = (len(self._assets), max_aid)
        return len(self._assets)

    def clear(self) -> None:
        """Clear all entries in memory."""
        with self._lock:
            self._assets.clear()
            self._by_meme.clear()
            self._db_key = None
            self._observed_db_sig = (0, 0)

    def size(self) -> int:
        """Return number of indexed assets currently in memory."""
        with self._lock:
            self._sync_db_context_unlocked()
            return len(self._assets)

    def load_from_db(self, session: Session | None = None) -> int:
        """Load `(asset_id, meme_id, phash, dhash)` for all hashed assets from DB (section 16.6)."""
        with self._lock:
            return self._load_unlocked(session=session)

    def _put_unlocked(
        self,
        asset_id: int,
        meme_id: int,
        phash: str | None,
        dhash: str | None,
        sort_order: int = 0,
    ) -> IndexedAsset | None:
        if not phash or not dhash:
            return None
        p_norm = phash.strip().lower()
        d_norm = dhash.strip().lower()
        p_int = _parse_hex64(p_norm)
        d_int = _parse_hex64(d_norm)

        aid = int(asset_id)
        mid = int(meme_id)
        prev = self._assets.get(aid)
        if prev is not None and prev.meme_id != mid:
            old_set = self._by_meme.get(prev.meme_id)
            if old_set is not None:
                old_set.discard(aid)
                if not old_set:
                    self._by_meme.pop(prev.meme_id, None)

        entry = IndexedAsset(
            asset_id=aid,
            meme_id=mid,
            phash=p_norm,
            dhash=d_norm,
            phash_int=p_int,
            dhash_int=d_int,
            sort_order=int(sort_order),
        )
        self._assets[aid] = entry
        self._by_meme.setdefault(mid, set()).add(aid)
        return entry

    def add_asset(
        self,
        asset_id: int,
        meme_id: int,
        phash: str | None,
        dhash: str | None,
        *,
        sort_order: int = 0,
    ) -> None:
        """Add or update an asset in the in-memory hash index."""
        with self._lock:
            if self._bind_current_db:
                cur_key, can_query = self._resolve_db_key_unlocked()
                if self._db_key != cur_key:
                    self._assets.clear()
                    self._by_meme.clear()
                    self._db_key = cur_key
                    self._observed_db_sig = (0, 0)
                    if can_query:
                        self._load_unlocked()
            self._put_unlocked(asset_id, meme_id, phash, dhash, sort_order=sort_order)

    def remove_asset(self, asset_id: int) -> None:
        """Remove a single asset from the in-memory hash index."""
        aid = int(asset_id)
        with self._lock:
            if self._bind_current_db:
                cur_key, _ = self._resolve_db_key_unlocked()
                if self._db_key is not None and self._db_key != cur_key:
                    self._assets.clear()
                    self._by_meme.clear()
                    self._db_key = cur_key
                    self._observed_db_sig = (0, 0)
                    return
            prev = self._assets.pop(aid, None)
            if prev is not None:
                s = self._by_meme.get(prev.meme_id)
                if s is not None:
                    s.discard(aid)
                    if not s:
                        self._by_meme.pop(prev.meme_id, None)

    def remove_meme(self, meme_id: int) -> None:
        """Remove all assets belonging to `meme_id` from the in-memory hash index."""
        mid = int(meme_id)
        with self._lock:
            if self._bind_current_db:
                cur_key, _ = self._resolve_db_key_unlocked()
                if self._db_key is not None and self._db_key != cur_key:
                    self._assets.clear()
                    self._by_meme.clear()
                    self._db_key = cur_key
                    self._observed_db_sig = (0, 0)
                    return
            aids = self._by_meme.pop(mid, None)
            if aids:
                for aid in aids:
                    self._assets.pop(aid, None)

    def move_asset(
        self,
        asset_id: int,
        new_meme_id: int,
        *,
        sort_order: int | None = None,
        session: Session | None = None,
    ) -> None:
        """Move `asset_id` to `new_meme_id` in memory (and sync `similar_pairs` if `session` is given)."""
        aid = int(asset_id)
        new_mid = int(new_meme_id)
        candidate_rows: list[dict[str, object]] = []
        same_meme_other_ids: list[int] = []

        with self._lock:
            self._sync_db_context_unlocked(session=session)
            entry = self._assets.get(aid)
            if entry is None:
                return
            old_mid = entry.meme_id
            if old_mid != new_mid:
                old_set = self._by_meme.get(old_mid)
                if old_set is not None:
                    old_set.discard(aid)
                    if not old_set:
                        self._by_meme.pop(old_mid, None)
                entry.meme_id = new_mid
                self._by_meme.setdefault(new_mid, set()).add(aid)
            if sort_order is not None:
                entry.sort_order = int(sort_order)

            if session is not None:
                same_meme_other_ids = [
                    other_id
                    for other_id in self._by_meme.get(new_mid, ())
                    if other_id != aid
                ]
                for other in self._assets.values():
                    if other.meme_id == new_mid or other.asset_id == aid:
                        continue
                    p_dist = (entry.phash_int ^ other.phash_int).bit_count()
                    if p_dist <= SIMILAR_MAX_DISTANCE:
                        d_dist = (entry.dhash_int ^ other.dhash_int).bit_count()
                        a_id, b_id = (aid, other.asset_id) if aid < other.asset_id else (other.asset_id, aid)
                        candidate_rows.append(
                            {
                                "asset_a": a_id,
                                "asset_b": b_id,
                                "phash_dist": p_dist,
                                "dhash_dist": d_dist,
                                "status": "open",
                            }
                        )

        if session is not None:
            from app.models import SimilarPair

            if same_meme_other_ids:
                session.execute(
                    delete(SimilarPair).where(
                        or_(
                            and_(
                                SimilarPair.asset_a == aid,
                                SimilarPair.asset_b.in_(same_meme_other_ids),
                            ),
                            and_(
                                SimilarPair.asset_b == aid,
                                SimilarPair.asset_a.in_(same_meme_other_ids),
                            ),
                        )
                    )
                )
            _insert_similar_rows_ignore(session, candidate_rows)

    def ensure_asset_loaded(self, asset_id: int, *, session: Session | None = None) -> bool:
        """Ensure `asset_id` is loaded in memory (reloading from DB if absent). Returns True if present."""
        aid = int(asset_id)
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            if aid in self._assets:
                return True
            self._load_unlocked(session=session)
            return aid in self._assets

    def ensure_meme_loaded(self, meme_id: int, *, session: Session | None = None) -> int:
        """Ensure hashed assets of `meme_id` are loaded in memory. Returns count of assets for `meme_id`."""
        mid = int(meme_id)
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            aids = self._by_meme.get(mid)
            if aids:
                return len(aids)
            self._load_unlocked(session=session)
            return len(self._by_meme.get(mid, ()))

    def search_by_hash(
        self,
        phash: str,
        dhash: str | None = None,
        *,
        max_distance: int = SIMILAR_MAX_DISTANCE,
        max_dhash_distance: int | None = None,
        limit: int | None = SEARCH_DEFAULT_LIMIT,
        exclude_meme_id: int | None = None,
        exclude_meme_ids: Collection[int] | None = None,
        session: Session | None = None,
    ) -> list[HashMatch]:
        """Query memes by perceptual hash distance (section 15.5 + Round 2 joint pHash/dHash).

        - When `max_dhash_distance is None`: matches `p_dist <= max_distance`, effective distance = `p_dist`.
        - When `max_dhash_distance` is given: matches `p_dist <= max_distance` OR
          (`dhash` is provided and `d_dist <= max_dhash_distance`); effective distance =
          `min(p_dist, d_dist)` when `d_dist <= max_dhash_distance`, else `p_dist`.
        - Ordered by `(effective_dist, p_dist, d_dist, -meme_id)`.
        """
        q_phash = _parse_hex64(phash)
        q_dhash = _parse_hex64(dhash) if dhash else None

        excluded: set[int] = set()
        if exclude_meme_id is not None:
            excluded.add(int(exclude_meme_id))
        if exclude_meme_ids:
            excluded.update(int(x) for x in exclude_meme_ids)

        # meme_id -> (effective_dist, p_dist, d_dist)
        best_by_meme: dict[int, tuple[int, int, int]] = {}

        with self._lock:
            self._sync_db_context_unlocked(session=session)
            for entry in self._assets.values():
                mid = entry.meme_id
                if excluded and mid in excluded:
                    continue
                p_dist = (q_phash ^ entry.phash_int).bit_count()
                d_dist = (q_dhash ^ entry.dhash_int).bit_count() if q_dhash is not None else 0

                if max_dhash_distance is None:
                    if p_dist > max_distance:
                        continue
                    eff_dist = p_dist
                else:
                    p_ok = p_dist <= max_distance
                    d_ok = q_dhash is not None and d_dist <= max_dhash_distance
                    if not (p_ok or d_ok):
                        continue
                    eff_dist = min(p_dist, d_dist) if d_ok else p_dist

                cand = (eff_dist, p_dist, d_dist)
                prev = best_by_meme.get(mid)
                if prev is None or cand < prev:
                    best_by_meme[mid] = cand

        ranked = sorted(
            best_by_meme.items(),
            key=lambda item: (item[1][0], item[1][1], item[1][2], -item[0]),
        )
        if limit is not None and limit >= 0:
            ranked = ranked[:limit]
        return [HashMatch(meme_id=mid, distance=dists[0]) for mid, dists in ranked]

    def find_similar_for_meme(
        self,
        meme_id: int,
        *,
        max_distance: int = SIMILAR_MAX_DISTANCE,
        max_dhash_distance: int | None = None,
        limit: int | None = SEARCH_DEFAULT_LIMIT,
        session: Session | None = None,
    ) -> list[HashMatch]:
        """Find similar memes using the cover (`sort_order=0`) hash of `meme_id`, excluding itself (15.5)."""
        mid = int(meme_id)
        cover_phash: str | None = None
        cover_dhash: str | None = None

        with self._lock:
            self._sync_db_context_unlocked(session=session)
            aids = self._by_meme.get(mid)
            if not aids:
                self._load_unlocked(session=session)
                aids = self._by_meme.get(mid)
            if aids:
                entries = [self._assets[aid] for aid in aids if aid in self._assets]
                if entries:
                    entries.sort(key=lambda e: (e.sort_order, e.asset_id))
                    cover_phash = entries[0].phash
                    cover_dhash = entries[0].dhash

        if cover_phash is None:
            from sqlalchemy.exc import OperationalError

            from app.models import MemeAsset

            try:
                with _use_session(session) as db:
                    row = db.execute(
                        select(MemeAsset.phash, MemeAsset.dhash)
                        .where(MemeAsset.meme_id == mid, MemeAsset.phash.is_not(None))
                        .order_by(MemeAsset.sort_order.asc(), MemeAsset.id.asc())
                        .limit(1)
                    ).first()
                    if row and row[0]:
                        cover_phash = str(row[0])
                        cover_dhash = str(row[1]) if row[1] else None
            except OperationalError:
                return []

        if not cover_phash:
            return []

        return self.search_by_hash(
            cover_phash,
            cover_dhash,
            max_distance=max_distance,
            max_dhash_distance=max_dhash_distance,
            limit=limit,
            exclude_meme_id=mid,
            session=session,
        )

    def _collect_pairs_for_entries_unlocked(
        self,
        new_entries: Sequence[IndexedAsset],
        *,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> list[dict[str, object]]:
        if not new_entries:
            return []
        rows_by_pair: dict[tuple[int, int], dict[str, object]] = {}
        for entry in new_entries:
            aid = entry.asset_id
            mid = entry.meme_id
            p_int = entry.phash_int
            d_int = entry.dhash_int
            for other in self._assets.values():
                if other.meme_id == mid or other.asset_id == aid:
                    continue
                p_dist = (p_int ^ other.phash_int).bit_count()
                if p_dist <= max_distance:
                    d_dist = (d_int ^ other.dhash_int).bit_count()
                    key = (aid, other.asset_id) if aid < other.asset_id else (other.asset_id, aid)
                    if key not in rows_by_pair:
                        rows_by_pair[key] = {
                            "asset_a": key[0],
                            "asset_b": key[1],
                            "phash_dist": p_dist,
                            "dhash_dist": d_dist,
                            "status": "open",
                        }
        return list(rows_by_pair.values())

    def register_new_assets(
        self,
        meme_id: int,
        assets: Sequence[tuple[int, str, str]],
        *,
        session: Session | None = None,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> int:
        """Add new `(asset_id, phash, dhash)` items for `meme_id` and write `similar_pairs` (10.2 / 16.6)."""
        if not assets:
            return 0
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            added: list[IndexedAsset] = []
            for idx, (asset_id, phash, dhash) in enumerate(assets):
                entry = self._put_unlocked(asset_id, meme_id, phash, dhash, sort_order=idx)
                if entry is not None:
                    added.append(entry)
            pair_rows = self._collect_pairs_for_entries_unlocked(added, max_distance=max_distance)

        if pair_rows:
            with _use_session(session) as db:
                _insert_similar_rows_ignore(db, pair_rows)
        return len(pair_rows)

    def on_assets_added(
        self,
        items: Sequence[tuple[int, int, str, str]],
        *,
        session: Session | None = None,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> int:
        """Add `(asset_id, meme_id, phash, dhash)` items and write `similar_pairs`."""
        if not items:
            return 0
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            added: list[IndexedAsset] = []
            for asset_id, meme_id, phash, dhash in items:
                entry = self._put_unlocked(asset_id, meme_id, phash, dhash)
                if entry is not None:
                    added.append(entry)
            pair_rows = self._collect_pairs_for_entries_unlocked(added, max_distance=max_distance)

        if pair_rows:
            with _use_session(session) as db:
                _insert_similar_rows_ignore(db, pair_rows)
        return len(pair_rows)

    def add_asset_and_compute_similar(
        self,
        asset_id: int,
        meme_id: int,
        phash: str | None,
        dhash: str | None,
        *,
        sort_order: int = 0,
        session: Session | None = None,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> int:
        """Add one asset to memory and insert qualifying `similar_pairs` (`phash_dist <= 12`)."""
        if not phash or not dhash:
            return 0
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            entry = self._put_unlocked(asset_id, meme_id, phash, dhash, sort_order=sort_order)
            if entry is None:
                return 0
            pair_rows = self._collect_pairs_for_entries_unlocked([entry], max_distance=max_distance)

        if pair_rows:
            with _use_session(session) as db:
                _insert_similar_rows_ignore(db, pair_rows)
        return len(pair_rows)

    def compute_similar_for_asset(
        self,
        asset_id: int,
        *,
        session: Session | None = None,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> int:
        """Compute and write `similar_pairs` for an already-indexed (or DB-stored) `asset_id`."""
        aid = int(asset_id)
        with self._lock:
            self._sync_db_context_unlocked(session=session)
            entry = self._assets.get(aid)
            if entry is None:
                from app.models import MemeAsset

                with _use_session(session) as db:
                    row = db.execute(
                        select(
                            MemeAsset.id,
                            MemeAsset.meme_id,
                            MemeAsset.phash,
                            MemeAsset.dhash,
                            MemeAsset.sort_order,
                        ).where(MemeAsset.id == aid)
                    ).first()
                if row and row[2] and row[3]:
                    entry = self._put_unlocked(
                        int(row[0]),
                        int(row[1]),
                        str(row[2]),
                        str(row[3]),
                        sort_order=int(row[4] or 0),
                    )
            if entry is None:
                return 0
            pair_rows = self._collect_pairs_for_entries_unlocked([entry], max_distance=max_distance)

        if pair_rows:
            with _use_session(session) as db:
                _insert_similar_rows_ignore(db, pair_rows)
        return len(pair_rows)

    def recompute_all_similar_pairs(
        self,
        *,
        session: Session | None = None,
        max_distance: int = SIMILAR_MAX_DISTANCE,
    ) -> int:
        """Reload all assets from DB and recompute all pairwise `similar_pairs` (`phash_dist <= 12`).

        Preserves `status='dismissed'` for pairs previously dismissed by an administrator.
        Returns total number of `similar_pairs` stored.
        """
        from app.models import SimilarPair

        with _use_session(session) as db:
            with self._lock:
                self._load_unlocked(session=db)
                entries = sorted(self._assets.values(), key=lambda e: e.asset_id)

            dismissed_pairs: set[tuple[int, int]] = {
                (int(a), int(b))
                for a, b in db.execute(
                    select(SimilarPair.asset_a, SimilarPair.asset_b).where(
                        SimilarPair.status == "dismissed"
                    )
                ).all()
            }

            pair_rows: list[dict[str, object]] = []
            n = len(entries)
            for i in range(n):
                ei = entries[i]
                aid = ei.asset_id
                mid = ei.meme_id
                p_i = ei.phash_int
                d_i = ei.dhash_int
                for j in range(i + 1, n):
                    ej = entries[j]
                    if ej.meme_id == mid:
                        continue
                    p_dist = (p_i ^ ej.phash_int).bit_count()
                    if p_dist <= max_distance:
                        d_dist = (d_i ^ ej.dhash_int).bit_count()
                        key = (aid, ej.asset_id)
                        pair_rows.append(
                            {
                                "asset_a": key[0],
                                "asset_b": key[1],
                                "phash_dist": p_dist,
                                "dhash_dist": d_dist,
                                "status": "dismissed" if key in dismissed_pairs else "open",
                            }
                        )

            db.execute(delete(SimilarPair))
            for offset in range(0, len(pair_rows), _INSERT_BATCH_SIZE):
                chunk = pair_rows[offset : offset + _INSERT_BATCH_SIZE]
                db.execute(sqlite_insert(SimilarPair).values(chunk))

            return len(pair_rows)


def _insert_similar_rows_ignore(session: Session, rows: Sequence[dict[str, object]]) -> None:
    if not rows:
        return
    from app.models import SimilarPair

    for offset in range(0, len(rows), _INSERT_BATCH_SIZE):
        chunk = list(rows[offset : offset + _INSERT_BATCH_SIZE])
        stmt = sqlite_insert(SimilarPair).values(chunk).on_conflict_do_nothing(
            index_elements=["asset_a", "asset_b"]
        )
        session.execute(stmt)


# ---------------------------------------------------------------------------
# Module-level singleton & convenience API (auto-bound to current DATA_DIR)
# ---------------------------------------------------------------------------
hash_index = HashIndex(bind_current_db=True)
index = hash_index


def clear() -> None:
    """Clear the global in-memory hash index."""
    hash_index.clear()


def size() -> int:
    """Return number of assets in the global in-memory hash index."""
    return hash_index.size()


def load_from_db(session: Session | None = None) -> int:
    """Load `(asset_id, meme_id, phash, dhash)` from DB into the global index."""
    return hash_index.load_from_db(session=session)


load_index = load_from_db
reload = load_from_db


def add_asset(
    asset_id: int,
    meme_id: int,
    phash: str | None,
    dhash: str | None,
    *,
    sort_order: int = 0,
) -> None:
    """Add or update an asset in memory without writing `similar_pairs`."""
    hash_index.add_asset(asset_id, meme_id, phash, dhash, sort_order=sort_order)


add = add_asset


def remove_asset(asset_id: int) -> None:
    """Remove an asset from the global in-memory hash index."""
    hash_index.remove_asset(asset_id)


remove = remove_asset


def remove_meme(meme_id: int) -> None:
    """Remove all assets of a meme from the global in-memory hash index."""
    hash_index.remove_meme(meme_id)


def move_asset(
    asset_id: int,
    new_meme_id: int,
    *,
    sort_order: int | None = None,
    session: Session | None = None,
) -> None:
    """Move an asset to another meme in memory (and sync `similar_pairs` when `session` is given)."""
    hash_index.move_asset(asset_id, new_meme_id, sort_order=sort_order, session=session)


move = move_asset


def register_new_assets(
    meme_id: int,
    assets: Sequence[tuple[int, str, str]],
    *,
    session: Session | None = None,
    max_distance: int = SIMILAR_MAX_DISTANCE,
) -> int:
    """Batch-add new `(asset_id, phash, dhash)` for `meme_id` and write `similar_pairs`."""
    return hash_index.register_new_assets(
        meme_id,
        assets,
        session=session,
        max_distance=max_distance,
    )


def on_assets_added(
    items: Sequence[tuple[int, int, str, str]],
    *,
    session: Session | None = None,
    max_distance: int = SIMILAR_MAX_DISTANCE,
) -> int:
    """Batch-add `(asset_id, meme_id, phash, dhash)` items and write `similar_pairs`."""
    return hash_index.on_assets_added(items, session=session, max_distance=max_distance)


def add_asset_and_compute_similar(
    asset_id: int,
    meme_id: int,
    phash: str | None,
    dhash: str | None,
    *,
    sort_order: int = 0,
    session: Session | None = None,
    max_distance: int = SIMILAR_MAX_DISTANCE,
) -> int:
    """Add single asset to memory and write `similar_pairs` (`phash_dist <= 12`)."""
    return hash_index.add_asset_and_compute_similar(
        asset_id,
        meme_id,
        phash,
        dhash,
        sort_order=sort_order,
        session=session,
        max_distance=max_distance,
    )


def compute_similar_for_asset(
    asset_id: int,
    *,
    session: Session | None = None,
    max_distance: int = SIMILAR_MAX_DISTANCE,
) -> int:
    """Compute and write `similar_pairs` for `asset_id`."""
    return hash_index.compute_similar_for_asset(
        asset_id,
        session=session,
        max_distance=max_distance,
    )


def recompute_all_similar_pairs(
    *,
    session: Session | None = None,
    max_distance: int = SIMILAR_MAX_DISTANCE,
) -> int:
    """Full O(N^2) pairwise recomputation of `similar_pairs` (`phash_dist <= 12`), preserving dismissed."""
    return hash_index.recompute_all_similar_pairs(session=session, max_distance=max_distance)


recompute_all = recompute_all_similar_pairs
rebuild_similar_pairs = recompute_all_similar_pairs


def ensure_asset_loaded(asset_id: int, *, session: Session | None = None) -> bool:
    """Ensure `asset_id` is present in the global hash index, reloading from DB if needed."""
    return hash_index.ensure_asset_loaded(asset_id, session=session)


def ensure_meme_loaded(meme_id: int, *, session: Session | None = None) -> int:
    """Ensure hashed assets of `meme_id` are loaded in the global hash index."""
    return hash_index.ensure_meme_loaded(meme_id, session=session)


def search_by_hash(
    phash: str,
    dhash: str | None = None,
    *,
    max_distance: int = SIMILAR_MAX_DISTANCE,
    max_dhash_distance: int | None = None,
    limit: int | None = SEARCH_DEFAULT_LIMIT,
    exclude_meme_id: int | None = None,
    exclude_meme_ids: Collection[int] | None = None,
    session: Session | None = None,
) -> list[HashMatch]:
    """Query up to `limit` (default 50) memes matching `max_distance` / `max_dhash_distance`."""
    return hash_index.search_by_hash(
        phash,
        dhash,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
        limit=limit,
        exclude_meme_id=exclude_meme_id,
        exclude_meme_ids=exclude_meme_ids,
        session=session,
    )


query_by_hash = search_by_hash
search_similar = search_by_hash
search = search_by_hash
query = search_by_hash


def search_by_image(
    data: bytes,
    *,
    max_distance: int = SIMILAR_MAX_DISTANCE,
    max_dhash_distance: int | None = None,
    limit: int | None = SEARCH_DEFAULT_LIMIT,
    session: Session | None = None,
) -> list[HashMatch]:
    """Compute pHash/dHash via 11.3 and search up to `limit` memes within `max_distance` / `max_dhash_distance`."""
    phash, dhash = image_proc.compute_hashes(data)
    return hash_index.search_by_hash(
        phash,
        dhash,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
        limit=limit,
        session=session,
    )


def find_similar_for_meme(
    meme_id: int,
    *,
    max_distance: int = SIMILAR_MAX_DISTANCE,
    max_dhash_distance: int | None = None,
    limit: int | None = SEARCH_DEFAULT_LIMIT,
    session: Session | None = None,
) -> list[HashMatch]:
    """Find similar memes using the cover (`sort_order=0`) hash of `meme_id`, excluding itself (15.5)."""
    return hash_index.find_similar_for_meme(
        meme_id,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
        limit=limit,
        session=session,
    )
