"""GPX adapter — safe XML parsing harness around gpxpy.

In-process only. No HTTP, no filesystem reads beyond the raw XML
string passed to ``parse``. Use ``defusedxml`` to disable DTDs and
external entities, then delegate to ``gpxpy.parse``.
"""
