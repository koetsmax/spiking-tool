# This script will launch both the server and controller from the repo root

# Launch the server
Start-Process -FilePath "python" -ArgumentList "server.py" -WorkingDirectory (Split-Path -Parent $PSScriptRoot) -NoNewWindow

# Launch the controller
Start-Process -FilePath "python" -ArgumentList "controller.py" -WorkingDirectory (Split-Path -Parent $PSScriptRoot) -NoNewWindow