# Build and push the spiking tool server image.
# Run from anywhere: it builds from the repo root (the folder above scripts/).
# Keys/config are NOT in the image — set them in Portainer / process env at run time (see .env.example).

docker build -t ghcr.io/koetsmax/spiking-tool-server:latest (Split-Path -Parent $PSScriptRoot)
if ($LASTEXITCODE -ne 0) {
    Write-Error "docker build failed"
    Exit $LASTEXITCODE
}
docker push ghcr.io/koetsmax/spiking-tool-server:latest
if ($LASTEXITCODE -ne 0) {
    Write-Error "docker push failed"
    Exit $LASTEXITCODE
}

# Host networking is needed for Wake-on-LAN broadcasts to reach the hold PCs:
# docker run --network host --env-file .env -v spiking-data:/data ghcr.io/koetsmax/spiking-tool-server:latest
