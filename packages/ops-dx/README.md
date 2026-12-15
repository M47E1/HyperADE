# HyperADE Ops DX

Pass the running `NodeApp` object to `stage_drop_to_media(drop_dir, filename, media_target)`.
This delegates to `NodeApp.save_media()` and shares its `_media_lock` with other uploads.
Pass a plain directory path only for an offline or exclusively owned media vault;
the path-based helper does not share the NodeApp lock or coordinate with other processes.
