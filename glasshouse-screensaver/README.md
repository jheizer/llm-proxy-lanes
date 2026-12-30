# GlassHouse Screensaver — LLM Proxy Lanes

![LLM Proxy Lanes screensaver preview](../docs/screensaver.gif)

A GlassHouse screen saver package for rooted LG webOS TVs that shows the
llm-proxy-lanes 3D cluster visualization full-screen (bouncing DVD-logo
style, neon jellyfish nodes, live lane state over WebSocket).

## Install

1. Edit `web/index.html` and replace `IP:PORT` with the address of your
   llm-proxy-lanes instance (e.g. `http://192.168.1.50:8111`).
2. Copy this folder to the TV:

   ```
   /var/lib/tvweb/screensavers/llm-proxy-lanes/
   ```

   So the TV has:

   ```
   /var/lib/tvweb/screensavers/llm-proxy-lanes/saver.json
   /var/lib/tvweb/screensavers/llm-proxy-lanes/web/index.html
   ```

3. Open the GlassHouse dashboard → Screensaver tab. The saver is listed
   under "Added on this TV" as `user-llm-proxy-lanes`. Select it and press
   **Start screen saver** to test.

## Notes

- The TV must be able to reach the proxy over the network (same VLAN or
  routed). If the preview goes black, check reachability first:
  `wget -qO- http://IP:PORT/health` from a telnet/SSH session on the TV.
- `runtime: "web"` requires a recent GlassHouse (web savers run
  `web/index.html` in the system screensaver app's web runtime).
- On webOS 12+, non-LG screensavers are held back behind a warning toggle
  in the Screensaver tab until enabled.