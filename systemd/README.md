# Systemd Service Templates

These hardened systemd unit files let you run **Positronic** reliably on a Linux host with privilege separation and nightly dream consolidation.

## Quick Setup

1. Create a dedicated unprivileged system user and directories:
   ```bash
   sudo useradd --system --create-home --shell /usr/sbin/nologin positronic
   sudo mkdir -p /opt/positronic /etc/positronic /var/lib/positronic /home/positronic/work
   sudo chown -R positronic:positronic /var/lib/positronic /home/positronic/work
   ```
2. Install Positronic into `/opt/positronic` and copy `config.example.json` to `/etc/positronic/config.json`.
3. Copy the unit files into `/etc/systemd/system/`, review paths and timezone, and enable them:
   ```bash
   sudo cp systemd/positronic-*.service systemd/positronic-*.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now positronic-core.service positronic-web.service positronic-dream.timer
   ```
4. Verify service status:
   ```bash
   systemctl status positronic-core positronic-web
   systemctl list-timers positronic-dream.timer
   ```
