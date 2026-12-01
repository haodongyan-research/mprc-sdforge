# Security policy

`sdforge` intentionally requests raw access to removable storage and invokes
filesystem tools. Treat each run as a privileged operation.

## Reporting

Do not open a public issue for a vulnerability that could cause writes to the
wrong disk, bypass the system-disk check, execute attacker-controlled commands,
or expose sensitive run information. Contact the maintainers privately through
the repository's security advisory feature.

Include the operating system, version, command, sanitized device metadata, and
the smallest reproducible case. Do not include personal paths, serial numbers,
or disk images.

## Operational guidance

- Download and verify images from a trusted source before using them.
- Pin the image with `--sha256`.
- Read `sdforge plan` and compare the device ID, path, capacity, model, serial,
  and operation boundaries.
- Keep unrelated external drives disconnected.
- Stop using a card if its reported capacity or identity changes during a run.
- Retain the `sdforge-runs/<timestamp>/run.json` record when diagnosing a failure.

The tool refuses the host system/boot disk and supported non-SD/USB buses. Those
checks are defense in depth; the operator remains responsible for choosing the
intended card.
