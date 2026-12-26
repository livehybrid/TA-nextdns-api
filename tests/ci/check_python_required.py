#!/usr/bin/env python3
"""Fail unless every Python entry point in the shipped tarball pins Python 3.13.

Reads the tarball itself (the artefact the release publishes), never the source tree:
every stanza of default/commands.conf and every [admin_external:*] stanza of
default/restmap.conf (and every input stanza of default/inputs.conf, if one is ever
added) must carry ``python.required = 3.13`` and ``python.version = python3``.
A handler or command without it runs on Splunk's own older Python and dies importing
the 3.13-only libraries vendored in lib/.

usage: check_python_required.py dist/<app>-<version>.tar.gz [required-python]
"""
import re
import sys
import tarfile


def stanzas(text):
    cur = None
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"\[(.+)\]$", line)
        if m:
            cur = out.setdefault(m.group(1), {})
        elif cur is not None and "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = v.strip()
    return out


def problems(tar_path, required="3.13"):
    bad = []
    with tarfile.open(tar_path) as tf:
        names = tf.getnames()
        roots = {n.split("/")[0] for n in names}
        if len(roots) != 1:
            return ["tarball has %d top-level directories: %s" % (len(roots), sorted(roots))]
        root = roots.pop()
        checked = 0
        for conf, wanted in (("commands.conf", lambda s: True),
                             ("restmap.conf", lambda s: s.startswith("admin_external:")),
                             ("inputs.conf", lambda s: "://" not in s and s != "default")):
            member = "%s/default/%s" % (root, conf)
            if member not in names:
                continue
            for stanza, kv in stanzas(tf.extractfile(member).read().decode("utf-8")).items():
                if not wanted(stanza):
                    continue
                checked += 1
                if kv.get("python.required") != required:
                    bad.append("%s [%s] has python.required = %r, need %r" % (conf, stanza, kv.get("python.required"), required))
                if kv.get("python.version") != "python3":
                    bad.append("%s [%s] has python.version = %r, need 'python3'" % (conf, stanza, kv.get("python.version")))
        if checked == 0:
            bad.append("no command or REST handler stanza found in %s: the check would pass on nothing" % tar_path)
    return bad


if __name__ == "__main__":
    errors = problems(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "3.13")
    for e in errors:
        print("::error::" + e)
    sys.exit(1 if errors else 0)
