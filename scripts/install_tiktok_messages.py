"""Install the Mac inbox worker alongside the existing OPC comment LaunchAgent."""
import os
from pathlib import Path
import plistlib
import shutil
import subprocess


def install():
    library = Path.home() / "Library"
    agents = library / "LaunchAgents"
    template = agents / "local.opc.tiktok-comments.plist"
    job = plistlib.loads(template.read_bytes())
    label = "local.opc.tiktok-messages"
    folder = library / "Application Support/OPC/messages"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for filename in ("collect_tiktok_comments.py", "daily_tiktok_comments.py", "daily_tiktok_messages.py"):
        target = folder / filename
        shutil.copyfile(Path(__file__).with_name(filename), target)
        target.chmod(0o600)
    log = str(library / "Logs/OPC-messages.log")
    job.update(Label=label, StandardOutPath=log, StandardErrorPath=log,
               ProgramArguments=["/usr/bin/caffeinate", "-i", "/usr/bin/python3", "-u",
                                 str(folder / "daily_tiktok_messages.py")])
    path = agents / (label + ".plist")
    path.write_bytes(plistlib.dumps(job))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)


if __name__ == "__main__":
    install()
