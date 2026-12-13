#!/usr/bin/env sh
# Install the agent + systemd timer. Run as root on the monitored server.
set -eu
install -d -m 0755 /opt/sentinel-agent
install -m 0755 sentinel_agent.py /opt/sentinel-agent/sentinel_agent.py
install -m 0644 sentinel-agent.service sentinel-agent.timer /etc/systemd/system/
if [ ! -f /etc/sentinel-agent.env ]; then
  install -m 0600 sentinel-agent.env.example /etc/sentinel-agent.env
  echo "Edit /etc/sentinel-agent.env, then: systemctl enable --now sentinel-agent.timer"
  exit 0
fi
systemctl daemon-reload
systemctl enable --now sentinel-agent.timer
systemctl list-timers sentinel-agent.timer --no-pager
