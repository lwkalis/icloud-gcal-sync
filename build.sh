#!/bin/sh
# Build the container image locally. Run from the project folder.
set -e
docker build -t icloud-gcal-sync:local .
