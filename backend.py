from __future__ import annotations

import uvicorn

from app.main import create_app
from app.settings import get_forwarded_allow_ips, get_host, get_port, load_dotenv


def main() -> None:
    load_dotenv()
    host = get_host()
    port = get_port()
    forwarded_allow_ips = get_forwarded_allow_ips()
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips,
    )


if __name__ == "__main__":
    main()
