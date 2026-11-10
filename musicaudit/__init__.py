"""musicaudit - discover, recommend and safely apply metadata for a music library.

Stages:
  DISCOVER   scan / analyze            read-only inventory in a local SQLite database
  RECOMMEND  recommend / review        proposals with source, confidence and evidence
  APPLY      approve / apply / restore explicit approval, verified writes, exact undo
"""
__version__ = "3.0.0"
