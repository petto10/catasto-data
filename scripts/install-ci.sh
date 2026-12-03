#!/usr/bin/env bash
set -euo pipefail

# Restrict APT to the standard Ubuntu sources used by these jobs.
apt_options=(
  -o Acquire::Retries=3
  -o Dir::Etc::sourceparts=-
  -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/ubuntu.sources
)
sudo apt-get "${apt_options[@]}" update
sudo apt-get "${apt_options[@]}" install -y --no-install-recommends gdal-bin python3-gdal
ogrinfo --version
