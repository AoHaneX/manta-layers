"""Bounds of the assistant interface. Every one is checked before the work it protects starts."""
MAX_OPERATIONS = 200  # operations in one batch
MAX_NEW_LAYERS = 500  # layers a batch may add
MAX_BATCH_IMAGES = 60  # image files a batch may import
MAX_IMAGE_FILE_BYTES = 100 * 1024 * 1024  # one imported image file
MAX_COMPOSED_FRAMES = 120  # frames of an animation composed from images
MAX_TEXT_CHARS = 20_000  # one text layer
MAX_NAME_CHARS = 200
MAX_PAGE = 200  # rows of a paginated list
DEFAULT_PAGE = 50
MAX_ANALYZED_LAYERS = 500  # pairs of layers are compared: n * n / 2
MAX_RESPONSE_CHARS = 150_000  # serialised JSON of one result
MAX_VARIANTS = 10
MAX_EXPORT_LAYERS = 100
# Project files: stricter than the editor, because a server answers many requests in a row.
MAX_PROJECT_FILE_BYTES = 1024 * 1024 * 1024
MAX_PROJECT_ASSET_BYTES = 768 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 30_000
# Previews returned to the assistant.
DEFAULT_PREVIEW_SIDE = 1024
MAX_PREVIEW_SIDE = 2048
MAX_INLINE_IMAGE_BYTES = 1_500_000
MAX_REGION_PIXELS = 16_000_000
# Largest animated export: decoded frames are held in memory (see app.file_flows).
MAX_ANIMATION_EXPORT_BYTES = 1536 * 1024 * 1024
MAX_EXPORT_FRAMES = 600
# Largest canvas rendered or exported in one piece (the editor allows 120 million; a server answers many calls).
MAX_EXPORT_PIXELS = 64_000_000
