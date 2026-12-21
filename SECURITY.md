# Security Policy

## Supported Versions

Only the latest commit on the `main` branch is actively supported with security updates.

| Version / Branch | Supported          |
| ---------------- | ------------------ |
| `main`           | :white_check_mark: |
| Older releases   | :x:                |

---

## 🔒 Reporting a Vulnerability

We take the security of **PC Remote Sentinel & Multi-PC Fleet Commander** seriously. If you discover a security vulnerability, please report it responsibly rather than opening a public issue on GitHub.

### How to Report
1. Open a **Private Security Advisory** via the GitHub repository's Security tab, or contact the maintainer directly.
2. Include in your report:
   - Description of the vulnerability and attack vector.
   - Step-by-step reproduction guide or proof-of-concept (PoC).
   - Potential impact on users, hardware, or API resources.

### Response Timeline
* **Initial Acknowledgement**: Within 48 hours.
* **Assessment & Fix**: Typically within 7 business days depending on severity.
* **Public Disclosure**: Coordinated after a patched version has been deployed.

---

## ⚠️ Security Best Practices for Users

1. **Protect your Telegram Bot Token**: Anyone with access to your bot token can control your bot. Never share it or commit it to public repositories.
2. **Configure `AUTHORIZED_USER_IDS`**: Always set your numeric Telegram ID in `.env` and `deploy_config.env`. Unlisted users are automatically rejected and logged.
3. **Keep Live Config Files in `.gitignore`**: The files `.env`, `deploy_config.env`, and `fleet.json` contain active secrets and must remain in `.gitignore`. Use the provided `.example` files as public templates.
4. **Choose a Strong `FLEET_SECRET`**: Set a long, random string for `FLEET_SECRET` to ensure your cross-network relay packets cannot be decrypted or forged.

---

## 🛡️ Built-in Security Controls

PC Remote Sentinel implements defense-in-depth security mechanisms:

### 1. Cryptographic Relay Security (AES-256-GCM)
- All remote telemetry, heartbeats, and commands transmitted across the Cloud Relay are encrypted using **AES-256-GCM** with a 12-byte random cryptographic nonce generated per message.
- Cryptographic verification tags ensure that message payloads cannot be tampered with in transit.
- **Post-quantum key exchange**: per-PC keys (`/securefleet`) are agreed with X25519 combined with ML-KEM-768 (FIPS 203). AES-256-GCM and HMAC-SHA-256 are not broken by known quantum attacks. Both PCs need `cryptography` 48 or newer; otherwise the exchange falls back to X25519 alone and the bot says so.
- **The TLS link to the broker is not post-quantum** on the default public broker, so confidentiality rests on the AES-256-GCM layer. That layer is only as strong as its key: let the bot generate the fleet secret (`/rotatesecret`) and do not type a memorable one.
- **Topic Hashing**: MQTT topic paths are derived from `SHA-256(FLEET_SECRET)` to prevent eavesdropping or topic enumeration on public brokers.

### 2. Intruder Detection & Alerting
- Any message, callback query, or button interaction from an unauthorized Telegram account is rejected instantly.
- Authorized owners receive an immediate notification alert containing the intruder's numeric Telegram ID, username, and attempted action.
- Built-in cooldown timers prevent notification flooding.

### 3. Signed LAN Requests
- The direct LAN API (port 9010) is plain HTTP, so the fleet secret is **never sent over it**. Every bot→agent request carries an HMAC-SHA256 signature over method, path, query, body hash, timestamp and a one-time nonce. Tampered, replayed or stale (>120 s) requests are rejected.
- Secret rotation over the LAN sends the new secret AES-GCM encrypted with the current one.
- The legacy `X-Agent-Secret` header is only honoured from loopback (`127.0.0.1`) during upgrades, or everywhere if you explicitly set `ALLOW_LEGACY_LAN_AUTH=true` (not recommended).
- The installer only opens ports 9010/8585 on **Private/Domain** firewall profiles, never Public Wi-Fi.

### 4. Role-Based Access Control
- Every button and command is checked against the manager's permission (`can_power`, `can_files`, `can_terminal`, ...). Button permissions are enforced centrally, so a hidden or forged button cannot bypass them.
- Plain chat messages (text-to-speech), voice notes and file uploads go through the same PIN and permission checks as commands.
- OTA agent code updates (button or file caption `update`) are **owner-only**.
- `/open` on anything other than an `http(s)://` URL launches a program, so it requires `can_terminal`.
- **Treat `can_terminal` as full control of the PC.** `/cmd` runs any shell command; its small keyword blocklist is a speed bump against accidents, not a security boundary.
- Live-cast links for managers without `can_input` are view-only: input, window and desktop control return 403.
- `@username` pre-authorizations expire after 72 hours (usernames can be re-registered by someone else), and the owner is alerted whenever one is claimed.
- PIN login: 5 attempts per 5 minutes and 15 per 24 hours, with an owner alert at 5 and 15 failures.

### 5. Installation Hardening
- `C:\PCSentinel` is restricted to Administrators, SYSTEM and the installing user. By default, new folders under `C:\` let *every* local account modify them, which would expose `agent.env` and allow rewriting `agent.py` (which runs elevated at logon).
- The network deployer (`deploy_network.bat`) only serves the installer allowlist, behind a random per-run URL token. It never serves `.env`, `fleet.json` or `managers.json`.
- Agent logs no longer include local variable dumps (`diagnose=False`), so secrets do not leak into `agent.log` on errors.

### 6. Cloud Relay Transport
- MQTT TLS certificates are verified by default. If a (private) broker presents an untrusted certificate, the agent falls back to unverified TLS so OTA updates can never strand a PC; payloads remain AES-GCM encrypted and replay-protected either way. Set `MQTT_TLS_STRICT=true` to refuse untrusted brokers, or `MQTT_TLS_INSECURE=true` to skip verification.
- Relay status messages with spoofed or wildcard PC names (`/ + #`) are ignored.

### 7. Hardware Concurrency Protection
- Camera and screen recording routines utilize mutex locking to prevent hardware race conditions or device driver crashes.

### Known Limitations
- **Shared fleet secret until you run `/securefleet`.** Until a PC has its own key it holds the shared `FLEET_SECRET`, so whoever controls such a PC can command every other PC that is still on the shared secret. Run `/securefleet` to give each PC its own key (agreed over a hybrid X25519 + ML-KEM-768 exchange, never sent over the network); the shared secret is then deleted from that PC and is only used to enroll new installs. Then rotate the shared secret with `/rotatesecret` if it may have leaked.
- **Agents hold the bot token** (for direct media upload). An agent compromise therefore also exposes the Telegram bot token.
- LAN responses (screenshots, command output) are signed-request but not encrypted. Prefer the cloud relay on untrusted networks.
- `deploy_network.bat` serves `deploy_config.env` (fleet secret + bot token) over plain HTTP to anyone holding the one-liner URL. Run it only on networks you trust, and stop it when you are done.
