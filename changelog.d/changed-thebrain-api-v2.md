- The server now speaks TheBrain API v2 (`/v2/` paths). Set
  `THEBRAIN_API_VERSION=v1` to go back. Times, the private default for new
  thoughts and repeated URL attachments keep their v1 behaviour (a repeated
  URL now answers the attachment it has, with `alreadyAttached: true`).
  Changed outputs: link thickness reads in pixels (`null` for the default),
  note appends start a new paragraph, and v2 refuses with 400 a PATCH naming a
  path it can't patch and a name over 1024 characters.
- Reparenting a thought with one parent moves its link with a single PATCH
  (`moved_link_id`), falling back to delete-and-create. A retype TheBrain
  refuses to PATCH is retried as a type link (`typeChangeVia: "type_link"`).
  See `docs/upstream-limitations.md` §6.
