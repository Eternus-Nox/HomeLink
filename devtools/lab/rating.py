"""The Supervisor's own rating_security(), fed with an app config after the Supervisor's own validation."""
import sys, yaml, types
from pathlib import Path
sys.path.insert(0, "/home/claude/ref/supervisor")
from supervisor.apps.validate import SCHEMA_APP_CONFIG
from supervisor.apps.model import AppModel
from supervisor.apps.utils import rating_security
from supervisor.utils.apparmor import validate_profile
def rate(folder):
    folder = Path(folder); cfg = SCHEMA_APP_CONFIG(yaml.safe_load((folder / "config.yaml").read_text()))
    class It(AppModel):
        def __init__(self): self.slug = cfg["slug"]
        data = property(lambda s: {**cfg, "location": str(folder)}); path_location = property(lambda s: folder)
        is_detached = is_installed = False
        # Home Assistant OS loads apparmor.txt when the app is installed; the name it then has is the app's own
        sys_host = property(lambda s: types.SimpleNamespace(apparmor=types.SimpleNamespace(exists=lambda _n: (folder / "apparmor.txt").exists())))
    assert validate_profile(cfg["slug"], folder / "apparmor.txt"); app = It()
    return app.apparmor, app.hassio_role, rating_security(app)
for f in sys.argv[1:]: print(f, *rate(f))
