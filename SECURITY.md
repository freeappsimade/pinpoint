# Security

## Reporting a problem

Please report security problems privately, not in a public issue. Use **Report a vulnerability** on this repository's **Security** tab. Say what you found, how to reproduce it, and which version you used (shown at the bottom of Search settings).

Only the latest release gets fixes.

## How the app protects you

- **It only listens on your own computer.** By default the app serves at `http://127.0.0.1` and can't be reached from other devices on your network.
- **Other websites can't use it.** It refuses requests addressed to any other host name, which blocks DNS-rebinding tricks. Anything that changes data must carry the app's own request header and come from the app's own page, which blocks cross-site requests.
- **Your data stays on your computer.** Jobs, marks and settings are kept in `data/` and `config/settings.json`. Neither is ever part of this repository or a release. Nothing is sent anywhere except requests to the companies' own career sites.
- **It's polite to those sites.** It identifies itself honestly, respects `robots.txt`, spaces out its requests, and stops reading a site that refuses it.
- **Its libraries are pinned** to exact versions in `requirements.txt`, and Dependabot proposes updates when a fix comes out.
