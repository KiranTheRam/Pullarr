"""Resource-limited decoder subprocess; never run untrusted codecs in the server.

Invoked by archive.py rather than using preexec_fn in a multithreaded process.
No decoded content or decoder diagnostics are written to application logs.
"""
import os
import resource
import sys
import zipfile


def unpack_rar(path: str, destination: str, limits: str) -> None:
    import ctypes as c
    import json
    import stat
    from ctypes.util import find_library
    from pathlib import Path, PurePosixPath

    from archive import ARCHIVE_EXTS, COPY_CHUNK, IMAGE_EXTS, ImportValidationError, safe_member_name

    byte_limit, entry_limit, member_limit, pack_limit, directory_limit = json.loads(limits)
    library = find_library("archive")
    if library is None:
        raise RuntimeError("libarchive is unavailable")
    lib = c.CDLL(library)
    pointer = c.c_void_p

    def bind(name, result, *args):
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = args
        return function

    create = bind("archive_read_new", pointer)
    free = bind("archive_read_free", c.c_int, pointer)
    open_file = bind("archive_read_open_filename", c.c_int, pointer, c.c_char_p, c.c_size_t)
    next_header = bind("archive_read_next_header", c.c_int, pointer, c.POINTER(pointer))
    read_data = bind("archive_read_data", c.c_ssize_t, pointer, pointer, c.c_size_t)
    pathname = bind("archive_entry_pathname_utf8", c.c_char_p, pointer)
    filetype = bind("archive_entry_filetype", c.c_uint, pointer)
    size_of = bind("archive_entry_size", c.c_int64, pointer)
    hardlink = bind("archive_entry_hardlink", c.c_char_p, pointer)
    encrypted = bind("archive_entry_is_encrypted", c.c_int, pointer)

    def checked(status):
        if status != 0:
            raise ImportValidationError("invalid archive: could not decode RAR")

    archive = create()
    if not archive:
        raise RuntimeError("could not initialize libarchive")
    expanded = entries = name_bytes = member_count = 0
    members = []
    entry = pointer()
    buffer = c.create_string_buffer(COPY_CHUNK)
    try:
        checked(bind("archive_read_support_format_rar", c.c_int, pointer)(archive))
        checked(bind("archive_read_support_format_rar5", c.c_int, pointer)(archive))
        checked(open_file(archive, os.fsencode(path), COPY_CHUNK))
        while (status := next_header(archive, c.byref(entry))) != 1:  # ARCHIVE_EOF
            checked(status)
            entries += 1
            if entries > entry_limit:
                raise ImportValidationError("invalid archive: too many entries")
            raw_name = pathname(entry)
            name_bytes += len(raw_name or b"")
            if name_bytes > directory_limit:
                raise ImportValidationError("invalid archive: RAR directory exceeds safety limit")
            name = raw_name.decode("utf-8") if raw_name else ""
            if not safe_member_name(name):
                raise ImportValidationError("invalid archive: unsafe member path")
            kind = filetype(entry)
            if kind not in (stat.S_IFREG, stat.S_IFDIR) or hardlink(entry) is not None:
                raise ImportValidationError("invalid archive: links and special files are not supported")
            if encrypted(entry):
                raise ImportValidationError("invalid archive: encrypted entries are not supported")
            if kind == stat.S_IFDIR:
                continue
            basename = PurePosixPath(name.replace("\\", "/")).name
            suffix = Path(basename).suffix.lower()
            if suffix in IMAGE_EXTS:
                # A page archive is handled by ordinary comic validation.
                print(json.dumps([expanded, entries, None]))
                return
            size = size_of(entry)
            if not 0 <= size <= member_limit:
                raise ImportValidationError("invalid archive: member exceeds safety limit")
            if expanded + size > byte_limit:
                raise ImportValidationError("invalid archive: expanded size exceeds safety limit")
            output = None
            if suffix in ARCHIVE_EXTS:
                member_count += 1
                if member_count <= pack_limit:
                    members.append((entries, basename))
                    # Never pass an archive-controlled pathname to filesystem APIs.
                    output = (Path(destination) / str(entries)).open("xb")
            decoded = 0
            try:
                while count := read_data(archive, buffer, len(buffer)):
                    if count < 0 or decoded + count > size:
                        raise ImportValidationError("invalid archive: could not decode RAR member")
                    decoded += count
                    if output is not None:
                        output.write(memoryview(buffer).cast("B")[:count])
            finally:
                if output is not None:
                    output.close()
            if decoded != size:
                raise ImportValidationError("invalid archive: incorrect decoded member size")
            expanded += decoded
        if member_count > pack_limit:
            raise ImportValidationError("invalid archive pack: too many archives")
        print(json.dumps([expanded, entries, members]))
    except ImportValidationError as exc:
        print(json.dumps(str(exc)))
    finally:
        free(archive)


def main() -> None:
    # Linux enforces address-space limits across exec, including libarchive's
    # dictionaries/solid blocks. Darwin lacks this facility; the parent monitors
    # decoder RSS there in addition to output and wall-clock limits.
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    action, path, *args = sys.argv[1:]
    if action == "rar-pack":
        unpack_rar(path, *args)
        return
    if action == "zip":
        with zipfile.ZipFile(path) as archive:
            info = archive.infolist()[int(args[0])]
            with archive.open(info) as source:
                while block := source.read(1024 * 1024):
                    sys.stdout.buffer.write(block)
        return
    decoder = args[0]
    os.execv(decoder, [decoder, "-tf" if action == "list" else "-xOf", path])


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Parent maps every decoder failure to a non-sensitive import error.
        sys.exit(1)
