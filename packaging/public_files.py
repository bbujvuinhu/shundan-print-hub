"""List public assets explicitly. Never sweep a developer's local sample directory."""
from hashlib import sha256
from pathlib import Path


FILES = (
    'assets/drill/1.xps',
    'assets/drill/2.xps',
    'assets/drill/3.xps',
    'assets/drill/4.xps',
    'assets/drill/5.xps',
    'assets/drill/6.xps',
    'assets/drill/7.xps',
    'assets/drill/8.xps',
    'assets/drill/9.xps',
    'assets/drill/OFL.txt',
    'assets/drill/recipe.json',
    'assets/icons/check_white.svg',
    'assets/icons/chevron_down.svg',
    'assets/icons/spin_down.svg',
    'assets/icons/spin_up.svg',
    'assets/shundan_icon.png',
    'assets/shundan_icon.ico',
    'carriers.json',
    'config/settings.json',
    'config/sort_presets.json',
    'skills/shundan-document/SKILL.md',
    'rules/00_sku_cluster_default.json',
    'rules/01_carrier_priority_zone.json',
    'rules/02_province_order_city.json',
    'rules/03_product_style_size.json',
    'rules/example_sku_plugin.py',
    'rules/README.md',
)
DEMO = {
    "assets/drill/1.xps": "c524cfddefd9ca5cdd9d532f7abf5b7dfa7cd2ed424e6bc9b665f1c9342f1cf4",
    "assets/drill/2.xps": "4b096f8da76f3dde8507142ea7e0f42ace14b1e69bf4967e992696e8097631c5",
    "assets/drill/3.xps": "65c156208c41a178f453f9679b0e50f493b633c0ea285aeffa8398630b5501b0",
    "assets/drill/4.xps": "4775fd8ce67a2eb418b9ab0ee36100de7a94d354802195f53a4d5bc4c5a27dcc",
    "assets/drill/5.xps": "3f419f32828b4de8aab0f2366d4b03e7ef3e806c943c3b9b2482b14056da0c3d",
    "assets/drill/6.xps": "df1ab21743a8e4713b363ceb722f91d183104a5dda10d7a77cbf7cc47db04e9e",
    "assets/drill/7.xps": "ce99b565fa8e8dda7259eef09d394f555e9822cd492ea6114481a7243a28e8e1",
    "assets/drill/8.xps": "92a02e98c4f4b406d04154c5ba71d3c0cfcbf8d5ac1d33b8c74f9cb826fa9808",
    "assets/drill/9.xps": "ed1e7ccd3079bc8917ea1730d4fb55376ccdee3ccc21a3a978ccdf0546aeb327"
}


def checked(path, name):
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"Missing packaged asset {name}")
    if name in DEMO and sha256(path.read_bytes()).hexdigest() != DEMO[name]:
        raise ValueError(f"Unexpected change to demo label {name}")


def assets(root):
    for name in FILES:
        checked(root / name, name)
        yield str(root / name), Path(name).parent.as_posix()


def check_dist(app):
    internal = app / "_internal"
    for name in FILES:
        checked(internal / name, name)
    for path in app.rglob("*"):
        if not path.is_file():
            continue
        name = path.relative_to(app).as_posix()
        source = name.removeprefix("_internal/")
        if source.startswith(("assets/", "config/", "skills/", "rules/")) or path.suffix.lower() in (".xps", ".oxps"):
            if not name.startswith("_internal/") or source not in FILES:
                raise ValueError(f"Unlisted packaged asset {name}")
