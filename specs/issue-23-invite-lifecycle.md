# Provider invite links

[Issue #23](https://github.com/clementbowe14/SwimCalendarAgentified/issues/23)

- A signed-in provider creates a link for a new client or one of their active clients. The server generates a 256-bit random token and expires the link after seven days.
- Providers see their own invitation history and can copy active links and revoke an invitation. Retrying a revocation preserves its original timestamp.
- The share link uses the configured client app origin. The list and revoke actions work if share-link configuration is unavailable.
- Public reads show the provider's public business and service information and the invite's own intake. Public location responses carry an address and leave geocoding to the server. A newly issued link starts with blank client details.
- Expired links return a terminal expiry state. Revoked and unknown links share an unavailable response, and public writes recheck the invite under the revoke lock.
- Verify both invitation types, the two public location modes, ownership and revocation on the live API. Issue #6 owns permanent client conversion and issue #62 owns email delivery.
