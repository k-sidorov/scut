# scut

This package is an alias for [scut-cli](https://pypi.org/project/scut-cli/). Installing it
installs `scut-cli` and gives you the `scut` command. **Install `scut-cli` instead** if you
can:

```bash
uv tool install scut-cli      # or: pip install scut-cli
```

If you have installed `scut` already, it works, with two differences under pip:

- `pip install -U scut` leaves an installed `scut-cli` as it is. Upgrade with
  `pip install -U scut-cli`.
- `pip uninstall scut` removes the `scut` command but leaves `scut-cli`. Restore the command
  with `pip install --force-reinstall --no-deps scut-cli`.

Documentation: <https://scut.readthedocs.io/>
