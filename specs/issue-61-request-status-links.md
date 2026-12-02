# Issue 61: Direct appointment request links

- Notification metadata uses an absolute client URL with the opaque request token in the fragment. The URL uses the configured client-app origin.
- A clean browser loads the current status with that request token alone. It can select a current alternative or open calendar actions for a confirmed appointment.
- Invalid and revoked tokens show a neutral unavailable state. An expired request explains how to ask the provider for a new invitation. Cached clients receive a generic time label without the original request details.
- The request token grants access to that request and its calendar actions. Public request responses omit the invitation token. API responses and browser status fetches use no-store and suppress referrers.
