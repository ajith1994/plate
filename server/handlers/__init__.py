# Handler package. Every handler has the same signature:
#   handle(parsed: dict, ctx: Context) -> Result
# Handlers touch the database ONLY through ctx.db and produce text ONLY
# through ctx.notify / the returned Result. The requesting user is ctx.user.
