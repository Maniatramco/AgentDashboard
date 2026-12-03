#!/bin/bash
# Workshop cloud VM setup (cloud-init). Installs Caddy (HTTPS) + the deploy receiver; GitHub Actions uploads the dashboard on merge to main.
set -ex
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y caddy python3 python3-jwt python3-cryptography
id workshop || useradd -r -m -d /opt/workshop -s /usr/sbin/nologin workshop
mkdir -p /opt/workshop/app /opt/workshop/data
echo "__B64__" | base64 -d > /opt/workshop/deploy.py
chown -R workshop: /opt/workshop; chmod 700 /opt/workshop/data
IP=$(curl -s https://api.ipify.org); DOMAIN="${IP//./-}.sslip.io"; echo "$DOMAIN" > /opt/workshop/domain
cat > /etc/systemd/system/workshop-deploy.service <<U
[Unit]
Description=Workshop deploy receiver
After=network-online.target
[Service]
User=workshop
ExecStart=/usr/bin/python3 /opt/workshop/deploy.py
Restart=always
[Install]
WantedBy=multi-user.target
U
cat > /etc/systemd/system/workshop.service <<U
[Unit]
Description=Workshop dashboard (cloud)
After=network-online.target
StartLimitIntervalSec=0
[Service]
User=workshop
Environment=WORKSHOP_DOMAIN=$DOMAIN WORKSHOP_DATA=/opt/workshop/data PYTHONUNBUFFERED=1
WorkingDirectory=/opt/workshop/app
ExecStart=/usr/bin/python3 /opt/workshop/app/cloud_app.py
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
U
cat > /etc/caddy/Caddyfile <<C
$DOMAIN {
  encode gzip
  header {
    Strict-Transport-Security "max-age=31536000"
    X-Frame-Options DENY
    X-Content-Type-Options nosniff
    Referrer-Policy same-origin
    -Server
  }
  handle /deploy {
    reverse_proxy 127.0.0.1:8081
  }
  handle {
    reverse_proxy 127.0.0.1:8765 {
      flush_interval -1
    }
  }
}
C
# OCI Ubuntu images block everything but SSH in iptables: open 443 (HTTPS) and 80 (redirect to HTTPS)
iptables -I INPUT 5 -p tcp --dport 443 -m state --state NEW -j ACCEPT
iptables -I INPUT 5 -p tcp --dport 80 -m state --state NEW -j ACCEPT
netfilter-persistent save || true
# automatic security updates
apt-get install -y unattended-upgrades
systemctl daemon-reload
systemctl enable --now workshop-deploy workshop
systemctl restart caddy
