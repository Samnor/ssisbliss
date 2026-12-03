#!/usr/bin/env bash
# Microsoft's Wide World Importers sample (MIT): its daily ETL package, the database projects of the source and
# the data warehouse, and the two databases as backups. A public estate written by someone else, to practise
# migrate-layers, migrate-dbt and migrate-verify on. Nothing of it goes in git: it lands in estates/wwi/ (ignored).
#
#   scripts/fetch-wwi.sh [dir]        # default estates/wwi
#
# The sources come from a pinned commit and the backups from the v1.0 release, each checked against its size and
# SHA-256, so a rerun gets the same files.
set -euo pipefail

DIR="${1:-$(cd "$(dirname "$0")/.." && pwd)/estates/wwi}"
REPO=https://github.com/microsoft/sql-server-samples
COMMIT=26dc1258b431470f515775b8c98ae77e1d66e39a
RELEASE="$REPO/releases/download/wide-world-importers-v1.0"
SAMPLE=samples/databases/wide-world-importers

# name, size, sha256 (filled in from the first fetch, 2026-12-03)
ASSETS=(
  "Daily.ETL.ispac 62618 17d0b0489171697db78ee4d132f45ca2c3bc4d3ce30f24a37191a0df623bba5d"
  "WideWorldImporters-Full.bak 127111168 e842bad6ce02f74f166947e559dab1b476edd7eaae3da2ab9e3f522f1dd87124"
  "WideWorldImportersDW-Full.bak 50044416 e2f4a37c2db3aa494ca8f7bee2f52372b3d2cceac2ec7e3aa3b140bd1e77bee5"
)

mkdir -p "$DIR/backups"

if [ ! -d "$DIR/src/.git" ]; then
  rm -rf "$DIR/src"
  git clone --quiet --filter=blob:none --no-checkout "$REPO.git" "$DIR/src"
  git -C "$DIR/src" sparse-checkout set --no-cone "/$SAMPLE/wwi-ssis/" "/$SAMPLE/wwi-ssdt/" "/$SAMPLE/wwi-dw-ssdt/" \
    "/license.txt"
fi
git -C "$DIR/src" -c advice.detachedHead=false checkout --quiet "$COMMIT"
for part in wwi-ssis wwi-ssdt wwi-dw-ssdt; do
  ln -sfn "src/$SAMPLE/$part" "$DIR/$part"
done
# --sql reads a folder per database, named as the database: copies, since a search below it does not follow links
rm -rf "$DIR/sql" && mkdir -p "$DIR/sql"
cp -R "$DIR/src/$SAMPLE/wwi-ssdt/wwi-ssdt" "$DIR/sql/WideWorldImporters"
cp -R "$DIR/src/$SAMPLE/wwi-dw-ssdt/wwi-dw-ssdt" "$DIR/sql/WideWorldImportersDW"

for line in "${ASSETS[@]}"; do
  read -r name size sha <<<"$line"
  file="$DIR/backups/$name"
  if [ ! -f "$file" ] || [ "$(wc -c <"$file" | tr -d ' ')" != "$size" ]; then
    echo "fetching $name ($((size / 1048576)) MB)"
    curl -fsSL --retry 3 -o "$file.part" "$RELEASE/$name"
    mv "$file.part" "$file"
  fi
  got=$(wc -c <"$file" | tr -d ' ')
  [ "$got" = "$size" ] || { echo "$name: $got bytes, expected $size" >&2; exit 1; }
  sum=$(shasum -a 256 "$file" | cut -d' ' -f1)
  case "$sha" in
    SHA_*) echo "$name: sha256 $sum (not pinned yet)" ;;
    "$sum") echo "$name: ok" ;;
    *) echo "$name: sha256 $sum, expected $sha" >&2; exit 1 ;;
  esac
done

echo "Wide World Importers in $DIR: wwi-ssis/wwi-ssis (the package), sql/ (the source and the warehouse, for --sql), backups/"
