#!/bin/sh
# Builds homelink-turn for both processor types from the official sources, at fixed versions.
# The same Go version gives the very same files, so you can check the ones in this folder.
# Needs git and Go 1.27.5. Usage: ./build.sh [folder for the sources]
set -e
here=$(cd "$(dirname "$0")" && pwd)
src=${1:-$(mktemp -d)}
get() {
  [ -d "$src/$1/.git" ] || git init -q "$src/$1"
  git -C "$src/$1" cat-file -e "$3^{commit}" 2>/dev/null || git -C "$src/$1" fetch -q --depth 1 "https://github.com/$2" "$3"
  git -C "$src/$1" checkout -q -f "$3"
}
get pturn pion/turn be6a4fb7f9a29849108738bfb3fb8ee03873060d
get stun pion/stun 45d610324d90b26e95024a7febcaa86fdc7f83d7
get ptransport pion/transport 7d39e845ac9c31ffb0460c5a93fb491c5b0c7c9b
get plogging pion/logging 39ff9235799bde6d2c7b3f5e21579159e5bbe332
get prandutil pion/randutil 3e7aefb6fd280d89fca72f1596348f1939525187
get pdtls pion/dtls 66a9ff3c4f211853c3908ba06c7cd103f9a917da
get anet wlynxg/anet 839bc3a920f1b87dd3ce1386e425aa5ef2e69d24
get crypto golang/crypto e3d827ec689428c63f8691979ac3058a4b1a4cb9
get net golang/net 58ee280cb858adbec19a82a7ed60523faa49953b
get sys golang/sys 705e4ffdf943cc1b235b125c5665d767d9e58a57
get time golang/time fb013b3d305a26f5ef5350a6eaffc7c87a200383
work=$(mktemp -d)
cp "$here"/*.go "$here/go.mod" "$work"
cd "$work"
set --
for m in pturn:github.com/pion/turn/v5 stun:github.com/pion/stun/v4 ptransport:github.com/pion/transport/v5 plogging:github.com/pion/logging prandutil:github.com/pion/randutil \
  pdtls:github.com/pion/dtls/v3 anet:github.com/wlynxg/anet crypto:golang.org/x/crypto net:golang.org/x/net sys:golang.org/x/sys time:golang.org/x/time; do
  # The libraries list what their tests need as well. Everything this program uses is named in go.mod.
  printf 'module %s\n\ngo 1.24\n' "${m#*:}" > "$src/${m%%:*}/go.mod"
  go mod edit -replace "${m#*:}=$src/${m%%:*}"
done
export GOFLAGS=-mod=mod GOPROXY=off GOTOOLCHAIN=local CGO_ENABLED=0 GOOS=linux
go vet .
for arch in amd64 arm64; do
  GOARCH=$arch go build -trimpath -buildvcs=false -ldflags "-s -w -buildid=" -o "$here/homelink-turn-$arch" .
done
cd "$here"
sha256sum homelink-turn-amd64 homelink-turn-arm64 | tee SHA256SUMS
