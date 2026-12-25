# Annotate temporary copies only. The caller verifies both Git blobs before
# using these line ranges. Each range encloses a complete shell command.
function check(first, last, label) {
    before[first] = "BEGIN " label
    after[last] = "PASS " label
}
function emit(label) { print "printf '%s\\n' 'STAGE_D " label "' >&3" }

BEGIN {
    if (source == "runner") {
        check(37,37,"package.download")
        check(38,38,"package.checksum")
        check(39,39,"package.extract")
        check(40,40,"package.selected-binary-match")
        check(41,41,"package.remove")
        check(45,45,"github.runner-class-os-arch")
        check(46,46,"github.debug-and-machine")
        check(47,48,"github.commit-ref-event-repository")
        check(49,49,"host.temp-and-docker-socket")
        check(50,52,"private.root-create")
        check(53,53,"private.register-cleanup-root")
        check(54,54,"private.create-directories")
        check(55,55,"tmpfs.disable-swap")
        check(56,56,"tmpfs.verify-swap-disabled")
        check(57,57,"tmpfs.mount-noswap")
        check(58,58,"tmpfs.verify-type")
        check(59,59,"tmpfs.verify-owner-mode")
        check(60,60,"private.create-workspace")
        check(61,61,"tools.enter-directory")
        check(64,64,"tools.openssh")
        check(65,65,"tools.python")
        check(66,66,"tools.docker-client")
        check(67,67,"tools.docker-engine")
        check(68,68,"tools.private-python-symlink")
        check(69,69,"docker.client-server-version")
        check(70,70,"tools.cli-and-age")
        check(71,71,"sdk.create-venv")
        check(72,72,"sdk.download-pip")
        check(73,73,"sdk.pip-checksum")
        check(74,74,"sdk.extract-pip")
        check(75,76,"sdk.install-locked-wheels")
        check(77,77,"sdk.remove-bootstrap")
        check(78,78,"docker.install-wrapper")
        check(80,80,"docker.read-image-pin")
        check(81,81,"docker.pull-by-digest")
        check(82,82,"docker.verify-platform")
        check(83,83,"github.return-to-workspace")
    } else if (source == "installer") {
        check(5,6,"supabase.download")
        check(7,8,"supabase.checksum")
        check(9,9,"supabase.extract")
        check(10,11,"age.download")
        check(12,12,"age.checksum")
        check(13,15,"age.extract-tools")
        check(16,16,"tools.set-modes")
        check(17,17,"supabase.version")
        check(18,18,"age.version")
        check(19,19,"age-keygen.version")
        check(20,20,"tools.remove-archives")
    } else exit 2
}
{
    if (NR in before) emit(before[NR])
    # Positions are relative to the verified Stage C runner blob. Keep the
    # original Ubuntu package download/hash/extraction/comparison, including
    # for Python; select the private ELF as its comparison target.
    if (source == "runner") {
        if (NR == 40) {
            print "  local installed=/usr/bin/$binary"
            print "  if [[ $binary == python3.12 ]]; then installed=$MF_ROOT/python/usr/bin/python3.12.elf; fi"
            sub("/usr/bin/\\$binary", "$installed")
        }
        if (NR == 65) {
            print "  bash \"$scripts/stage_d_python.sh\" \"$MF_ROOT\""
            print "  local python=$MF_ROOT/python/usr/bin/python3"
        }
        if (NR == 68) $0 = "  [[ \"$(readlink -f \"$python\")\" == \"$MF_ROOT/python/usr/bin/python3.12\" ]]"
        if (NR == 71 || NR == 74) sub("/usr/bin/python3", "\"$python\" -ISB")
        if (NR == 75) {
            # Insert just the verified pip bootstrap. Ignore PYTHONHOME,
            # PYTHONPATH, user site and the current working directory.
            sub(/PYTHONPATH=.* -sB -m pip/, "\"$MF_ROOT/sdk/bin/python\" -IB -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module(\"pip\",run_name=\"__main__\")' \"$PWD/bootstrap\"")
        }
        if (NR == 80) sub("/usr/bin/python3", "\"$MF_ROOT/sdk/bin/python\"")
    }
    print
    if (source == "runner" && NR == 71)
        print "  \"$MF_ROOT/sdk/bin/python\" -IB \"$scripts/stage_d_verify_python.py\" \"$MF_ROOT\" base"
    if (source == "runner" && NR == 78) {
        # Linux shebangs must contain an absolute, whitespace-free interpreter
        # path and fit in the kernel's binfmt_script buffer.
        print "  [[ $MF_ROOT =~ ^/[a-zA-Z0-9_./-]+$ && ${#MF_ROOT} -lt 220 ]]"
        print "  sed -i \"1c#!$MF_ROOT/sdk/bin/python -IB\" \"$MF_ROOT/bin/docker\""
        print "  \"$MF_ROOT/sdk/bin/python\" -IB \"$scripts/stage_d_verify_python.py\" \"$MF_ROOT\" sdk"
    }
    if (NR in after) emit(after[NR])
}
