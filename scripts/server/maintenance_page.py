"""Write the page shown while ONE instance of the portal is locked (D-145, D-147):
``sudo /usr/bin/python3 -I /opt/leg-platform/<instance>/app/scripts/server/maintenance_page.py <instance>
"<instance name>" [<website>]`` (``docs/DEPLOYMENT.md`` 12.6).

Fills ``scripts/server/maintenance.html`` with the instance name and website (HTML-escaped; the website only as a plain
https address, else left out) and writes ``/var/www/leg-platform-<instance>/maintenance/leg-maintenance.html`` (root,
0644, public: nginx serves it as the 503 page of that instance and its web process reads it,
``leg_platform.vulnerabilities.gate``).
"""

import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))

import server_common  # noqa: E402

from leg_platform.vulnerabilities import maintenance  # noqa: E402


def write(name, website, output, template=None):
    template = Path(template or maintenance.TEMPLATE)
    output = Path(output)
    page = maintenance.fill(template.read_text(encoding="utf-8"), name, website)
    output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = output.with_name("." + output.name + ".tmp")
    if os.path.lexists(temporary):
        os.unlink(temporary)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    if hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o644)  # nginx and the service user read it, whatever the umask of sudo is
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(page)
    os.replace(temporary, output)
    return output


USAGE = ('Usage: sudo /usr/bin/python3 -I /opt/leg-platform/<instance>/app/scripts/server/maintenance_page.py '
         '<instance> "<instance name>" [<https website>]')


def main(argv, layout=None):
    if not 2 <= len(argv) <= 3:
        print(USAGE, file=sys.stderr)
        return 2
    if layout is None:
        try:
            layout = server_common.instance_layout_for(argv[:1])
        except server_common.Refused as error:
            print(f"Refused: {error}", file=sys.stderr)
            return 2
    try:
        path = write(argv[1], argv[2] if len(argv) == 3 else "", layout.maintenance_page)
    except ValueError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 2
    print(f"Written: {path}")
    return 0


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(main(sys.argv[1:]))
