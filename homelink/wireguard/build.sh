#!/bin/sh
# Builds homelink-wireguard for both processor types from the official sources, at fixed versions.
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
get wireguard WireGuard/wireguard-go b3bc704ef0ee21a36298601a9e1e5ff90377ac52
get gvisor google/gvisor 00570df3b3b0258c16a4169361bf4a93e5dba5f5
get crypto golang/crypto e3d827ec689428c63f8691979ac3058a4b1a4cb9
get net golang/net 58ee280cb858adbec19a82a7ed60523faa49953b
get sys golang/sys 705e4ffdf943cc1b235b125c5665d767d9e58a57
get time golang/time fb013b3d305a26f5ef5350a6eaffc7c87a200383
get btree google/btree aeba20f7a1e1315badec4eca4fdc9f754f5f880a
get exp golang/exp b60be12c20010b3fc5d29fa008f89d4517932505
work=$(mktemp -d)
cp "$here"/*.go "$here/go.mod" "$work"
cd "$work"
# gVisor and the Go libraries list far more than this program uses. Everything it does use is named here.
for m in gvisor:gvisor.dev/gvisor wireguard:golang.zx2c4.com/wireguard crypto:golang.org/x/crypto net:golang.org/x/net exp:golang.org/x/exp; do
  printf 'module %s\n\ngo 1.27\n' "${m#*:}" > "$src/${m%%:*}/go.mod"
done
go mod edit -replace "golang.zx2c4.com/wireguard=$src/wireguard" -replace "gvisor.dev/gvisor=$src/gvisor" -replace "golang.org/x/crypto=$src/crypto" \
  -replace "golang.org/x/net=$src/net" -replace "golang.org/x/exp=$src/exp" -replace "golang.org/x/sys=$src/sys" -replace "golang.org/x/time=$src/time" -replace "github.com/google/btree=$src/btree"
export GOFLAGS=-mod=mod GOPROXY=off GOTOOLCHAIN=local CGO_ENABLED=0 GOOS=linux
go vet .
for arch in amd64 arm64; do
  GOARCH=$arch go build -trimpath -buildvcs=false -ldflags "-s -w -buildid=" -o "$here/homelink-wireguard-$arch" .
done
cd "$here"
sha256sum homelink-wireguard-amd64 homelink-wireguard-arm64 | tee SHA256SUMS
