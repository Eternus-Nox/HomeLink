#!/bin/bash
# Makes the release zip: bash devtools/pack.sh /where/to/put/it
# Every file gets a date 12 hours back. A zip has no time zone, so with the date of "now" the files
# could lie in the future for the reader, and Home Assistant then sees no change in its apps folder.
set -e
here=$(cd "$(dirname "$0")/.." && pwd); out=$(cd "${1:-.}" && pwd)
version=$(sed -n 's/^version: "\(.*\)"/\1/p' "$here/homelink/config.yaml"); zip="$out/HomeLink-$version.zip"
[ -e "$zip" ] && { echo "$zip is already there"; exit 1; }
work=$(mktemp -d); cp -a "$here" "$work/HomeLink"
rm -rf "$work/HomeLink/.git" "$work/HomeLink/.gitignore" "$work/HomeLink/.gitattributes"
find "$work" \( -name __pycache__ -o -name .ruff_cache \) -prune -exec rm -r {} +
stamp=$(TZ=UTC date -d '12 hours ago' '+%Y-%m-%d %H:%M:00')
export TZ=UTC; find "$work" -depth -exec touch -d "$stamp" {} +
(cd "$work"; zip -qrX "$zip" HomeLink); rm -r "$work"
python3 -I - "$zip" <<'P'
import sys, time, zipfile
limit = time.gmtime(time.time() - 11.5 * 3600)[:6]
late = [i.filename for i in zipfile.ZipFile(sys.argv[1]).infolist() if i.date_time > limit]
sys.exit(f"dated too late: {late[:5]}") if late else print("dates OK")
P
echo "$zip"
