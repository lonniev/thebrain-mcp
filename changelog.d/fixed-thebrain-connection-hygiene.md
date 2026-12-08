- TheBrain API clients no longer keep cookies. api.bra.in sets Azure's
  `ARRAffinity` cookie, and replaying it pinned every call in a patron's
  hour-long session to one App Service instance, so one bad instance kept
  failing that patron until the session expired.
- A patron session's HTTP client is now closed when the session is replaced,
  cleared or found expired, after a grace period for calls already using it.
  Before, expired sessions' connection pools stayed open for the life of
  the process.
