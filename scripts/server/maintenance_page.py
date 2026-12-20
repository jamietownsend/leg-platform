"""Write the page shown while the portal is locked (D-145): ``sudo leg-maintenance-page "<instance name>" [<website>]``.

Fills ``scripts/server/maintenance.html`` with the instance name and website (HTML-escaped; the website only as a plain
https address, else left out) and writes ``/var/www/leg-platform/maintenance/leg-maintenance.html`` (root, 0644): nginx
serves it as its 503 page and the web process of the portal reads it (``leg_platform.vulnerabilities.gate``).
"""

import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))

import server_common  # noqa: E402

from leg_platform.vulnerabilities import maintenance  # noqa: E402


def write(name, website="", output=None, template=None):
    template = Path(template or maintenance.TEMPLATE)
    output = Path(output or maintenance.INSTALLED)
    page = maintenance.fill(template.read_text(encoding="utf-8"), name, website)
    output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = output.with_name("." + output.name + ".tmp")
    if os.path.lexists(temporary):
        os.unlink(temporary)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(page)
    os.replace(temporary, output)
    return output


def main(argv):
    if not 1 <= len(argv) <= 2:
        print('Usage: leg-maintenance-page "<instance name>" [<https website>]', file=sys.stderr)
        return 2
    try:
        path = write(argv[0], argv[1] if len(argv) == 2 else "")
    except ValueError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 2
    print(f"Written: {path}")
    return 0


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(main(sys.argv[1:]))
