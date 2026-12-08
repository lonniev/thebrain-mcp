- `TheBrainAPIError` now has typed subclasses: `TheBrainHTTPError` (with
  `status`, `method` and `endpoint`), `TheBrainNotFoundError` (404),
  `TheBrainRateLimitedError` (429, with the parsed `Retry-After`),
  `TheBrainUpstreamError` (5xx), and `TheBrainTransportError`, whose
  `maybe_sent` says whether the request could have reached TheBrain. Every
  error keeps the message callers saw before.
