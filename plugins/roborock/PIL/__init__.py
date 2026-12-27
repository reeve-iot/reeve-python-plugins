"""Takes the place of Pillow, which only the pictures of maps need and which is too big for a plugin package.

The device library loads Pillow whether it draws or not. This package has the names it loads, and refuses to draw.
"""
