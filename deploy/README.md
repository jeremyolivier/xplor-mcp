# Deployment

Units for a systemd host, with the code in `/opt/xplor-mcp`:

- `xplor-mcp.service` runs the server as an unprivileged, sandboxed user
- `xplor-mcp-backup.timer` copies the database every day and keeps 14 copies

## Install or migrate from a service running as root

Take a snapshot first. With Incus, from the host:

```bash
incus snapshot create xplor-mcp before-hardening
```

Then, as root on the server:

```bash
cd /opt/xplor-mcp && git pull
useradd --system --home-dir /var/lib/xplor-mcp --shell /usr/sbin/nologin xplor-mcp

# uv keeps its Python under /root by default, where the service can't read it.
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
rm -rf .venv && uv sync --locked --no-dev --managed-python

systemctl stop xplor-mcp        # skip on a first install
install -d -o xplor-mcp -g xplor-mcp -m 700 /var/lib/xplor-mcp
# Migration only: bring the existing members and clients along.
install -o xplor-mcp -g xplor-mcp -m 600 \
    /root/.xplor-mcp/xplor-mcp.db /root/.xplor-mcp/device_id /var/lib/xplor-mcp/

cp deploy/xplor-mcp.service deploy/xplor-mcp-backup.* /etc/systemd/system/
systemctl daemon-reload
systemctl enable xplor-mcp xplor-mcp-backup.timer
systemctl restart xplor-mcp xplor-mcp-backup.timer
curl --fail http://127.0.0.1:8000/healthz
```

Inside an Incus container, the image's own drop-in turns off `NoNewPrivileges`,
`ProtectKernelTunables` and `ProtectControlGroups`. The other protections apply.

Versions before persistent sessions kept OAuth tokens in memory, so members
have to reconnect once after that migration. Later restarts keep them connected.

## Restore a backup

```bash
systemctl stop xplor-mcp
install -o xplor-mcp -g xplor-mcp -m 600 \
    /var/lib/xplor-mcp/backups/<file>.db /var/lib/xplor-mcp/xplor-mcp.db
systemctl start xplor-mcp
```

Backups stay on the same machine and contain the members' Xplor tokens: copy
them elsewhere only to a place you trust.
