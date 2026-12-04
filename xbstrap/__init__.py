# SPDX-License-Identifier: MIT

import argparse
import importlib.metadata
import json
import os
import random
import shutil
import subprocess
import sys
import tarfile
import urllib.parse

import colorama
import yaml

import xbstrap.base
import xbstrap.cli_utils
import xbstrap.exceptions
import xbstrap.pack
import xbstrap.util as _util
import xbstrap.vcs_utils as _vcs_utils
from xbstrap.util import eprint

# ---------------------------------------------------------------------------------------
# Command line parsing.
# ---------------------------------------------------------------------------------------

main_parser = argparse.ArgumentParser()
main_parser.add_argument("-v", dest="verbose", action="store_true", help="verbose")
main_parser.add_argument(
    "--version", action="version", version=importlib.metadata.version("xbstrap")
)
main_parser.add_argument(
    "--debug-cfg-files",
    action="store_true",
    default=False,
    help="write .out.yml files (to debug YAML file processing)",
)
main_parser.add_argument(
    "--ignore-cfg-cache",
    action="store_true",
    default=False,
    help="do not read cache YAML configuration",
)
main_parser.add_argument(
    "-S", type=str, dest="source_dir", help="source dir (in place of bootstrap.link)"
)
main_parser.add_argument(
    "-C", type=str, dest="build_dir", help="build dir (in place of cwd)", default=""
)
main_parser.add_argument(
    "--quiet",
    action="store_true",
    default=False,
    help="redirect stdout of packages to /dev/null",
)
main_subparsers = main_parser.add_subparsers(dest="command")


def config_for_args(args):
    return xbstrap.base.Config(
        args.build_dir,
        changed_source_root=args.source_dir,
        debug_cfg_files=args.debug_cfg_files,
        ignore_cfg_cache=args.ignore_cfg_cache,
        quiet=args.quiet,
    )


def do_runtool(args):
    cfg = config_for_args(args)

    tool_pkgs = []
    workdir = None
    context = None
    subject = None
    for_package = False

    if args.build is not None:
        pkg = cfg.get_target_pkg(args.build)

        context = "build"
        workdir = "@THIS_BUILD_DIR@"
        subject = pkg.build

        tool_pkgs.extend(cfg.get_tool_pkg(name) for name in pkg.tool_dependencies)
        args = args.opts
        for_package = True
    else:
        if "--" not in args.opts:
            main_parser.error("tools and arguments must be separated by --")

        d = args.opts.index("--")
        tools = args.opts[:d]
        args = args.opts[(d + 1) :]

        if not args:
            main_parser.error("no command given")

        for name in tools:
            tool_pkgs.append(cfg.get_tool_pkg(name))

    has_containerless = any(x.containerless for x in tool_pkgs)

    xbstrap.base.run_program(
        cfg,
        context,
        subject,
        args,
        tool_pkgs=tool_pkgs,
        workdir=workdir,
        for_package=for_package,
        containerless=has_containerless,
        virtual_tools=subject.virtual_tools if subject else [],
    )


do_runtool.parser = main_subparsers.add_parser("runtool")
do_runtool.parser.add_argument("--build", type=str)
do_runtool.parser.add_argument("opts", nargs=argparse.REMAINDER)


def do_init(args):
    if not os.access(os.path.join(args.src_root, "bootstrap.yml"), os.F_OK):
        raise RuntimeError("Given src_root does not contain a bootstrap.yml")
    elif os.path.exists("bootstrap.link"):
        _util.log_warn("bootstrap.link already exists, skipping...")
    else:
        os.symlink(os.path.join(args.src_root, "bootstrap.yml"), "bootstrap.link")

    cfg = config_for_args(args)
    if cfg.cargo_config_toml is not None:
        eprint("Creating cargo-home/config.toml")
        os.makedirs("cargo-home", exist_ok=True)
        shutil.copy(os.path.join(args.src_root, cfg.cargo_config_toml), "cargo-home/config.toml")

        build_yml = cfg.container_build_yml
        if cfg.container_runtime is not None and "build_mount" in build_yml:
            build_root = build_yml["build_mount"]
            source_root = build_yml["src_mount"]
        else:
            eprint("Using non-Docker build")
            build_root = os.getcwd()
            source_root = os.path.abspath(args.src_root)

        with open("cargo-home/config.toml", "r") as f:

            def substitute(varname):
                if varname == "SOURCE_ROOT":
                    return source_root
                elif varname == "BUILD_ROOT":
                    return build_root

            content = xbstrap.base.replace_at_vars(f.read(), substitute)

        with open("cargo-home/config.toml", "w") as f:
            f.write(content)


do_init.parser = main_subparsers.add_parser("init")
do_init.parser.add_argument("src_root", type=str)


def handle_plan_args(cfg, plan, args):
    if args.randomize_plan is not None:
        if args.randomize_plan == 0:
            seed = random.getrandbits(64)
            _util.log_info(f"Using seed {seed} for plan randomization")
            plan.ordering_prng = random.Random(seed)
        else:
            _util.log_info(f"Using seed {args.randomize_plan} for plan randomization")
            plan.ordering_prng = random.Random(args.randomize_plan)

    if args.dry_run:
        plan.dry_run = True
    if args.explain:
        plan.explain = True
    if args.check:
        plan.check = True
    if args.update:
        plan.update = True
    if args.recursive:
        plan.recursive = True
    if args.paranoid:
        plan.paranoid = True
    if args.reset:
        plan.reset = xbstrap.base.ResetMode.RESET
    if args.hard_reset:
        plan.reset = xbstrap.base.ResetMode.HARD_RESET
    if args.restrict_updates:
        plan.restrict_updates = True
    if args.only_wanted:
        plan.only_wanted = True
    if args.keep_going:
        plan.keep_going = True

    if args.progress_file is not None:
        plan.progress_file = xbstrap.cli_utils.open_file_from_cli(args.progress_file, "wt")

    if args.sysroot_isolation is not None:
        plan.isolate_sysroots = args.sysroot_isolation


handle_plan_args.parser = argparse.ArgumentParser(add_help=False)
handle_plan_args.parser.add_argument(
    "--randomize-plan",
    nargs="?",
    type=int,
    const=0,
    metavar="SEED",
    help="randomize the order of steps",
)
handle_plan_args.parser.add_argument(
    "-n", "--dry-run", action="store_true", help="compute a plan but do not execute it"
)
handle_plan_args.parser.add_argument(
    "--explain", action="store_true", help="explain the plan in more detail"
)
handle_plan_args.parser.add_argument(
    "-c",
    "--check",
    action="store_true",
    help="skip packages that are already built/installed/etc.",
)
handle_plan_args.parser.add_argument(
    "-u", "--update", action="store_true", help="check for package updates"
)
handle_plan_args.parser.add_argument(
    "--recursive", action="store_true", help="recursively run build steps that are out of date"
)
handle_plan_args.parser.add_argument(
    "--paranoid",
    action="store_true",
    help="also consider unlikely updates (e.g., changes of git tags)",
)
handle_plan_args.parser.add_argument(
    "--reset",
    action="store_true",
    help="reset repository state; risks loss of local commits!",
)
handle_plan_args.parser.add_argument(
    "--hard-reset",
    action="store_true",
    help="clean and reset repository state; risks loss of local changes and commits!",
)
handle_plan_args.parser.add_argument(
    "--restrict-updates",
    action="store_true",
    help="restrict updates to packages that are explicitly wanted on the command line",
)
handle_plan_args.parser.add_argument(
    "--only-wanted",
    action="store_true",
    help="fail steps that are not explicitly wanted",
)
handle_plan_args.parser.add_argument(
    "--keep-going",
    action="store_true",
    help="continue running even if some build steps fail",
)
handle_plan_args.parser.add_argument(
    "--progress-file",
    type=str,
    help="file that receives machine-ready progress notifications",
)
handle_plan_args.parser.add_argument(
    "--sysroot-isolation",
    action=argparse.BooleanOptionalAction,
    help="force-enable or force-disable sysroot isolation",
)


def do_list_srcs(args):
    cfg = config_for_args(args)
    for src in cfg.all_sources():
        eprint("Source: {}".format(src.name))


do_list_srcs.parser = main_subparsers.add_parser("list-srcs")


def do_fetch(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    if args.all:
        for src in cfg.all_sources():
            eprint("Fetching  {}".format(src.name))
            plan.wanted.add((xbstrap.base.Action.FETCH_SRC, src))
    else:
        for src_name in args.source:
            src = cfg.get_source(src_name)
            plan.wanted.add((xbstrap.base.Action.FETCH_SRC, src))

    plan.run_plan()


do_fetch.parser = main_subparsers.add_parser("fetch", parents=[handle_plan_args.parser])
do_fetch.parser.add_argument("--all", action="store_true")
do_fetch.parser.add_argument("source", nargs="*", type=str)


def do_checkout(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    if args.all:
        for src in cfg.all_sources():
            eprint("Checking Out  {}".format(src.name))
            plan.wanted.add((xbstrap.base.Action.CHECKOUT_SRC, src))
    else:
        for src_name in args.source:
            src = cfg.get_source(src_name)
            plan.wanted.add((xbstrap.base.Action.CHECKOUT_SRC, src))

    plan.run_plan()


do_checkout.parser = main_subparsers.add_parser("checkout", parents=[handle_plan_args.parser])
do_checkout.parser.add_argument("--all", action="store_true")
do_checkout.parser.add_argument("source", nargs="*", type=str)


def do_patch(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    if args.all:
        for src in cfg.all_sources():
            eprint("Patching  {}".format(src.name))
            plan.wanted.add((xbstrap.base.Action.PATCH_SRC, src))
    else:
        for src_name in args.source:
            src = cfg.get_source(src_name)
            plan.wanted.add((xbstrap.base.Action.PATCH_SRC, src))

    plan.run_plan()


do_patch.parser = main_subparsers.add_parser("patch", parents=[handle_plan_args.parser])
do_patch.parser.add_argument("--all", action="store_true")
do_patch.parser.add_argument("source", nargs="*", type=str)


def do_regenerate(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    if args.all:
        for src in cfg.all_sources():
            eprint("Regenerating  {}".format(src.name))
            plan.wanted.add((xbstrap.base.Action.REGENERATE_SRC, src))
    else:
        for src_name in args.source:
            src = cfg.get_source(src_name)
            plan.wanted.add((xbstrap.base.Action.REGENERATE_SRC, src))

    plan.run_plan()


do_regenerate.parser = main_subparsers.add_parser("regenerate", parents=[handle_plan_args.parser])
do_regenerate.parser.add_argument("--all", action="store_true")
do_regenerate.parser.add_argument("source", nargs="*", type=str)


def select_tools(cfg, args):
    if args.all:
        return [tool for tool in cfg.all_tools() if tool.is_default]
    else:
        sel = [cfg.get_tool_pkg(name) for name in args.tools]

        if args.build_deps_of is not None:
            for pkg_name in args.build_deps_of:
                pkg = cfg.get_target_pkg(pkg_name)
                for tool in pkg.tool_dependencies:
                    sel.append(cfg.get_tool_pkg(tool))

        # Deduplicate sel
        sel = list(dict.fromkeys(sel))

        return sel


select_tools.parser = argparse.ArgumentParser(add_help=False)
select_tools.parser.add_argument("--all", action="store_true")
select_tools.parser.add_argument("--build-deps-of", type=str, action="append")
select_tools.parser.add_argument("tools", nargs="*", type=str)


def reconfigure_and_recompile_tools(plan, args, sel):
    if args.reconfigure:
        for tool in sel:
            plan.wanted.add((xbstrap.base.Action.CONFIGURE_TOOL, tool))
            for stage in tool.all_stages():
                plan.wanted.add((xbstrap.base.Action.COMPILE_TOOL_STAGE, stage))
    elif args.recompile:
        for tool in sel:
            for stage in tool.all_stages():
                plan.wanted.add((xbstrap.base.Action.COMPILE_TOOL_STAGE, stage))


reconfigure_tools_parser = argparse.ArgumentParser(add_help=False)
reconfigure_tools_parser.add_argument("--reconfigure", action="store_true")
reconfigure_tools_parser.set_defaults(reconfigure=False, recompile=False)

recompile_tools_parser = argparse.ArgumentParser(add_help=False)
recompile_tools_parser.add_argument("--recompile", action="store_true")
recompile_tools_parser.set_defaults(reconfigure=False, recompile=False)


def do_configure_tool(args):
    cfg = config_for_args(args)
    sel = select_tools(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.CONFIGURE_TOOL, pkg) for pkg in sel])
    plan.run_plan()


do_configure_tool.parser = main_subparsers.add_parser(
    "configure-tool", parents=[handle_plan_args.parser, select_tools.parser]
)


def do_compile_tool(args):
    cfg = config_for_args(args)
    sel = select_tools(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_recompile_tools(plan, args, sel)
    plan.wanted.update(
        [
            (xbstrap.base.Action.COMPILE_TOOL_STAGE, stage)
            for pkg in sel
            for stage in pkg.all_stages()
        ]
    )
    plan.run_plan()


do_compile_tool.parser = main_subparsers.add_parser(
    "compile-tool",
    parents=[handle_plan_args.parser, select_tools.parser, reconfigure_tools_parser],
)


def do_install_tool(args):
    cfg = config_for_args(args)
    sel = select_tools(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_recompile_tools(plan, args, sel)
    plan.wanted.update(
        [
            (xbstrap.base.Action.INSTALL_TOOL_STAGE, stage)
            for pkg in sel
            for stage in pkg.all_stages()
        ]
    )
    plan.run_plan()


do_install_tool.parser = main_subparsers.add_parser(
    "install-tool",
    parents=[
        handle_plan_args.parser,
        select_tools.parser,
        reconfigure_tools_parser,
        recompile_tools_parser,
    ],
)


def select_pkgs(cfg, args):
    if args.all:
        return [pkg for pkg in cfg.all_pkgs() if pkg.is_default]
    else:
        if args.command == "run":
            return [cfg.get_target_pkg(name) for name in args.pkg]
        else:
            sel = [cfg.get_target_pkg(name) for name in args.packages]

            if args.installed:
                sel.extend(cfg.get_installed_pkgs())

            if args.deps_of is not None:
                for pkg_name in args.deps_of:
                    pkg = cfg.get_target_pkg(pkg_name)
                    sel.append(pkg)
                    for dep_name in pkg.discover_recursive_pkg_dependencies():
                        dep = cfg.get_target_pkg(dep_name)
                        sel.append(dep)

            return sel


select_pkgs.parser = argparse.ArgumentParser(add_help=False)
select_pkgs.parser.add_argument("--all", action="store_true")
select_pkgs.parser.add_argument("--installed", action="store_true")
select_pkgs.parser.add_argument("--deps-of", type=str, action="append")
select_pkgs.parser.add_argument("packages", nargs="*", type=str)


def reconfigure_and_rebuild_pkgs(plan, args, sel, no_pack=False):
    if args.reconfigure:
        for pkg in sel:
            plan.wanted.add((xbstrap.base.Action.CONFIGURE_PKG, pkg.build))
            plan.wanted.add((xbstrap.base.Action.BUILD_PKG, pkg.build))
            if no_pack:
                return
            if plan.cfg.use_xbps:
                plan.wanted.add((xbstrap.base.Action.PACK_PKG, pkg))
    elif args.rebuild:
        for pkg in sel:
            plan.wanted.add((xbstrap.base.Action.BUILD_PKG, pkg.build))
            if no_pack:
                return
            if plan.cfg.use_xbps:
                plan.wanted.add((xbstrap.base.Action.PACK_PKG, pkg))


reconfigure_pkgs_parser = argparse.ArgumentParser(add_help=False)
reconfigure_pkgs_parser.add_argument("--reconfigure", action="store_true")
reconfigure_pkgs_parser.set_defaults(reconfigure=False, rebuild=False)

rebuild_pkgs_parser = argparse.ArgumentParser(add_help=False)
rebuild_pkgs_parser.add_argument("--rebuild", action="store_true")
rebuild_pkgs_parser.set_defaults(reconfigure=False, rebuild=False)


def do_configure(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.CONFIGURE_PKG, pkg.build) for pkg in sel])
    plan.run_plan()


do_configure.parser = main_subparsers.add_parser(
    "configure", parents=[handle_plan_args.parser, select_pkgs.parser]
)


def do_build(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_rebuild_pkgs(plan, args, sel, no_pack=True)
    plan.wanted.update([(xbstrap.base.Action.BUILD_PKG, pkg.build) for pkg in sel])
    plan.run_plan()


do_build.parser = main_subparsers.add_parser(
    "build",
    parents=[handle_plan_args.parser, reconfigure_pkgs_parser, select_pkgs.parser],
)


def do_reproduce_build(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_rebuild_pkgs(plan, args, sel, no_pack=True)
    plan.wanted.update([(xbstrap.base.Action.REPRODUCE_BUILD_PKG, pkg.build) for pkg in sel])
    plan.run_plan()


do_reproduce_build.parser = main_subparsers.add_parser(
    "reproduce-build",
    parents=[handle_plan_args.parser, reconfigure_pkgs_parser, select_pkgs.parser],
)


def do_pack(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_rebuild_pkgs(plan, args, sel, no_pack=True)
    plan.wanted.update([(xbstrap.base.Action.PACK_PKG, pkg) for pkg in sel])
    plan.run_plan()


do_pack.parser = main_subparsers.add_parser(
    "pack",
    parents=[handle_plan_args.parser, reconfigure_pkgs_parser, select_pkgs.parser],
)


def do_reproduce_pack(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_rebuild_pkgs(plan, args, sel, no_pack=True)
    plan.wanted.update([(xbstrap.base.Action.REPRODUCE_PACK_PKG, pkg) for pkg in sel])
    plan.run_plan()


do_reproduce_pack.parser = main_subparsers.add_parser(
    "reproduce-pack",
    parents=[handle_plan_args.parser, reconfigure_pkgs_parser, select_pkgs.parser],
)


def do_download(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)

    if cfg.pkg_archives_url is None:
        raise RuntimeError("No repository URL in bootstrap.yml")

    _util.try_mkdir(cfg.package_out_dir)

    for pkg in sel:
        url = urllib.parse.urljoin(cfg.pkg_archives_url + "/", pkg.name + ".tar.gz")
        _util.log_info("Downloading package {} from {}".format(pkg.name, url))
        _util.interactive_download(url, pkg.archive_file)

        xbstrap.base.try_rmtree(pkg.staging_dir)
        os.mkdir(pkg.staging_dir)
        with tarfile.open(pkg.archive_file, "r:gz") as tar:
            for info in tar:
                tar.extract(info, pkg.staging_dir)


do_download.parser = main_subparsers.add_parser("download-archive", parents=[select_pkgs.parser])


def do_download_tool(args):
    cfg = config_for_args(args)
    sel = select_tools(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.PULL_ARCHIVE, tool) for tool in sel])
    plan.run_plan()


do_download_tool.parser = main_subparsers.add_parser(
    "download-tool-archive",
    parents=[
        handle_plan_args.parser,
        select_tools.parser,
    ],
)
do_download_tool.parser.set_defaults(_impl=do_download_tool)


def do_install(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    reconfigure_and_rebuild_pkgs(plan, args, sel)
    plan.wanted.update([(xbstrap.base.Action.INSTALL_PKG, pkg) for pkg in sel])
    plan.run_plan()


do_install.parser = main_subparsers.add_parser(
    "install",
    parents=[
        handle_plan_args.parser,
        reconfigure_pkgs_parser,
        rebuild_pkgs_parser,
        select_pkgs.parser,
    ],
)


def select_rootfses(cfg, args):
    if args.all:
        return list(cfg.all_rootfses())
    if not args.rootfses:
        return [cfg.get_rootfs()]
    return [cfg.get_rootfs(name) for name in args.rootfses]


select_rootfses.parser = argparse.ArgumentParser(add_help=False)
select_rootfses.parser.add_argument("--all", action="store_true", help="select all rootfses")
select_rootfses.parser.add_argument(
    "rootfses", nargs="*", type=str, help="names of rootfses (default: the default rootfs)"
)


def do_prepare_rootfs(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    sel = select_rootfses(cfg, args)
    plan.wanted.update([(xbstrap.base.Action.PREPARE_ROOTFS, rootfs) for rootfs in sel])
    plan.run_plan()


do_prepare_rootfs.parser = main_subparsers.add_parser(
    "prepare-rootfs",
    parents=[handle_plan_args.parser, select_rootfses.parser],
)
do_prepare_rootfs.parser.set_defaults(_impl=do_prepare_rootfs)


def do_archive_rootfs(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    sel = select_rootfses(cfg, args)
    plan.wanted.update([(xbstrap.base.Action.ARCHIVE_ROOTFS, rootfs) for rootfs in sel])
    plan.run_plan()


do_archive_rootfs.parser = main_subparsers.add_parser(
    "archive-rootfs",
    parents=[handle_plan_args.parser, select_rootfses.parser],
)
do_archive_rootfs.parser.set_defaults(_impl=do_archive_rootfs)


def do_archive_tool(args):
    cfg = config_for_args(args)
    sel = select_tools(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.ARCHIVE_TOOL, tool) for tool in sel])
    plan.run_plan()


do_archive_tool.parser = main_subparsers.add_parser(
    "archive-tool", parents=[handle_plan_args.parser, select_tools.parser]
)


def do_archive(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.ARCHIVE_PKG, pkg.build) for pkg in sel])
    plan.run_plan()


do_archive.parser = main_subparsers.add_parser(
    "archive", parents=[handle_plan_args.parser, select_pkgs.parser]
)

# ----------------------------------------------------------------------------------------


def do_pull_pack(args):
    cfg = config_for_args(args)
    sel = select_pkgs(cfg, args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    plan.wanted.update([(xbstrap.base.Action.PULL_PKG_PACK, pkg) for pkg in sel])
    plan.run_plan()


pull_pack_parser = main_subparsers.add_parser(
    "pull-pack", parents=[handle_plan_args.parser, select_pkgs.parser]
)
pull_pack_parser.set_defaults(_impl=do_pull_pack)


def do_pull_rootfs(args):
    cfg = config_for_args(args)
    cfg.rootfs_archives_override = args.repository_url
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)
    sel = select_rootfses(cfg, args)
    plan.wanted.update([(xbstrap.base.Action.PULL_ROOTFS, rootfs) for rootfs in sel])
    plan.run_plan()


do_pull_rootfs.parser = main_subparsers.add_parser(
    "pull-rootfs",
    parents=[handle_plan_args.parser, select_rootfses.parser],
)
do_pull_rootfs.parser.add_argument(
    "--repository-url",
    type=str,
    help="pull from this repository instead of repositories.rootfs_archives",
)
do_pull_rootfs.parser.set_defaults(_impl=do_pull_rootfs)

# ----------------------------------------------------------------------------------------


def do_gc(args):
    xbstrap.base.gc_sysroot_volumes(dry_run=not args.force)
    xbstrap.base.gc_rootfs(dry_run=not args.force)


do_gc.parser = main_subparsers.add_parser(
    "gc",
    help="remove sysroot volumes of deleted build directories and unused rootfs layers"
    " (requires -f)",
)
do_gc.parser.add_argument(
    "-f",
    "--force",
    action="store_true",
    help="remove volumes and layers instead of only printing them",
)
do_gc.parser.set_defaults(_impl=do_gc)


def do_list_tools(args):
    cfg = config_for_args(args)
    for tool in cfg.all_tools():
        print(tool.name)


do_list_tools.parser = main_subparsers.add_parser("list-tools")


def do_list_rootfses(args):
    cfg = config_for_args(args)
    for rootfs in cfg.all_rootfses():
        print(rootfs.name, rootfs.version)


do_list_rootfses.parser = main_subparsers.add_parser(
    "list-rootfses", help="print the name and version of each rootfs"
)
do_list_rootfses.parser.set_defaults(_impl=do_list_rootfses)


def do_list_pkgs(args):
    cfg = config_for_args(args)
    for tool in cfg.all_pkgs():
        print(tool.name)


do_list_pkgs.parser = main_subparsers.add_parser("list-pkgs")


def do_run_task(args):
    args.all = False

    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    if args.pkg:
        sel = select_pkgs(cfg, args)
        for task_name in args.task:
            task = sel[0].build.get_task(task_name)
            if not task:
                raise RuntimeError(
                    "task {} of package {} not found".format(args.task[0], task_name)
                )
            plan.wanted.add((xbstrap.base.Action.RUN_PKG, task))
    elif args.tool:
        args.tools = args.tool
        sel = select_tools(cfg, args)
        for task_name in args.task:
            task = sel[0].get_task(task_name)
            if not task:
                raise RuntimeError("task {} of tool {} not found".format(args.task[0], task_name))
            plan.wanted.add((xbstrap.base.Action.RUN_TOOL, task))
    else:
        for task_name in args.task:
            task = cfg.get_task(task_name)
            if not task:
                raise RuntimeError("task {} not found".format(task_name))
            plan.wanted.add((xbstrap.base.Action.RUN, task))

    plan.run_plan()


do_run_task.parser = main_subparsers.add_parser("run", parents=[handle_plan_args.parser])
group = do_run_task.parser.add_mutually_exclusive_group(required=False)
group.add_argument("--pkg", nargs=1, required=False, type=str)
group.add_argument("--tool", nargs=1, required=False, type=str)
do_run_task.parser.add_argument("task", nargs="+", type=str)

# ----------------------------------------------------------------------------------------

var_commits_parser = main_subparsers.add_parser("variable-commits")
var_commits_subparsers = var_commits_parser.add_subparsers(dest="command")


def do_var_commits_fetch(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    for src in cfg.all_sources():
        if not src.has_variable_checkout_commit:
            continue
        plan.wanted.add((xbstrap.base.Action.FETCH_SRC, src))

    plan.run_plan()


do_var_commits_fetch.parser = var_commits_subparsers.add_parser(
    "fetch", parents=[handle_plan_args.parser]
)
do_var_commits_fetch.parser.set_defaults(_impl=do_var_commits_fetch)


def do_var_commits_determine(args):
    cfg = config_for_args(args)

    out_yml = dict()
    for src in cfg.all_sources():
        if not src.has_variable_checkout_commit:
            continue
        out_yml[src.name] = src.determine_variable_checkout_commit()

    if args.json:
        json.dump(out_yml, sys.stdout)
    else:
        print(yaml.dump(out_yml), end="")


var_commits_determine_parser = var_commits_subparsers.add_parser("determine")
var_commits_determine_parser.set_defaults(_impl=do_var_commits_determine)
var_commits_determine_parser.add_argument("--json", action="store_true")

# ----------------------------------------------------------------------------------------

rolling_parser = main_subparsers.add_parser("rolling-versions")
rolling_subparsers = rolling_parser.add_subparsers(dest="command")


def do_rolling_fetch(args):
    cfg = config_for_args(args)
    plan = xbstrap.base.Plan(cfg)
    handle_plan_args(cfg, plan, args)

    for src in cfg.all_sources():
        if not src.is_rolling_version:
            continue
        plan.wanted.add((xbstrap.base.Action.FETCH_SRC, src))

    plan.run_plan()


do_rolling_fetch.parser = rolling_subparsers.add_parser("fetch", parents=[handle_plan_args.parser])
do_rolling_fetch.parser.set_defaults(_impl=do_rolling_fetch)


def do_rolling_determine(args):
    cfg = config_for_args(args)
    out_yml = dict()
    for src in cfg.all_sources():
        if not src.is_rolling_version:
            continue
        out_yml[src.name] = src.determine_rolling_id()

    if args.json:
        json.dump(out_yml, sys.stdout)
    else:
        print(yaml.dump(out_yml), end="")


do_rolling_determine.parser = rolling_subparsers.add_parser("determine")
do_rolling_determine.parser.add_argument("--json", action="store_true")
do_rolling_determine.parser.set_defaults(_impl=do_rolling_determine)

# ----------------------------------------------------------------------------------------


def do_prereqs(args):
    comps = set(args.components)
    valid_comps = ["cbuildrt", "debootstrap", "xbps", "xmu"]
    if not comps.issubset(valid_comps):
        raise RuntimeError(f"Unknown component given; choose from: {valid_comps}")

    home = _util.find_home()
    bin_dir = os.path.join(home, "bin")
    _util.try_mkdir(home)
    _util.try_mkdir(bin_dir)

    if "cbuildrt" in comps:
        url = "https://github.com/managarm/cbuildrt"
        url += "/releases/latest/download/cbuildrt-linux-x86_64-static.tar"
        tar_path = os.path.join(home, "cbuildrt.tar")

        _util.log_info(f"Downloading cbuildrt from {url}")
        _util.interactive_download(url, tar_path)
        with tarfile.open(tar_path, "r") as tar:
            for info in tar:
                if info.name == "cbuildrt":
                    tar.extract(info, bin_dir)
        os.chmod(os.path.join(bin_dir, "cbuildrt"), 0o755)
    if "debootstrap" in comps:
        url = "https://salsa.debian.org/installer-team/debootstrap/-/archive/1.0.142/debootstrap-1.0.142.tar.gz"
        tar_path = os.path.join(home, "debootstrap.tar.gz")

        debootstrap_dir = os.path.join(home, "debootstrap")
        xbstrap.base.try_rmtree(debootstrap_dir)
        _util.try_mkdir(debootstrap_dir)

        with open(os.path.join(debootstrap_dir, "arch"), "w") as f:
            uname = os.uname()
            if uname.machine == "x86_64":
                f.write("amd64")
            elif uname.machine == "aarch64":
                f.write("arm64")
            elif uname.machine in ["i386", "i486", "i586", "i686"]:
                f.write("i386")
            else:
                raise RuntimeError(f"Unsupported architecture: {uname.machine}")

        scripts_dir = os.path.join(debootstrap_dir, "scripts")
        _util.try_mkdir(scripts_dir)

        _util.log_info(f"Downloading debootstrap from {url}")
        _util.interactive_download(url, tar_path)
        with tarfile.open(tar_path, "r:gz") as tar:
            for info in tar:
                name = info.name.split("/", 1)[-1]
                if name == "debootstrap":
                    info.name = "debootstrap"
                    tar.extract(info, bin_dir)
                elif name == "functions":
                    info.name = "functions"
                    tar.extract(info, debootstrap_dir)
                elif os.path.dirname(name) == "scripts":
                    info.name = os.path.basename(name)
                    tar.extract(info, scripts_dir)
    if "xbps" in comps:
        url = "https://repo-default.voidlinux.org/static"
        url += "/xbps-static-static-0.60.4_1.x86_64-musl.tar.xz"
        tar_path = os.path.join(home, "xbps.tar.xz")

        _util.log_info(f"Downloading xbps from {url}")
        _util.interactive_download(url, tar_path)
        with tarfile.open(tar_path, "r:xz") as tar:
            for info in tar:
                if os.path.dirname(info.name) == "./usr/bin":
                    info.name = os.path.basename(info.name)
                    tar.extract(info, bin_dir)
    if "xmu" in comps:
        info_url = (
            "https://api.github.com/repos/managarm/xbstrap-maintainer-utilities/releases/latest"
        )
        releases = json.load(urllib.request.urlopen(info_url))
        url = releases["tarball_url"]
        tar_path = os.path.join(home, f"xmu-{releases['name']}.tar.gz")

        _util.log_info(f"Downloading xmu {releases['name']} from {url} to {tar_path}")
        _util.interactive_download(url, tar_path)
        with tarfile.open(tar_path, "r") as tar:
            for info in tar:
                if "/" not in info.name:
                    commit = info.name[-7:]
                tar.extract(info, bin_dir)

        extract_dir = os.path.join(bin_dir, f"managarm-xbstrap-maintainer-utilities-{commit}")
        dest_dir = os.path.join(bin_dir, "xmu")

        xbstrap.base.try_rmtree(dest_dir)
        shutil.move(extract_dir, dest_dir)
        if shutil.which("npm") is None:
            _util.log_err("npm not found")
            return
        _util.log_info("Installing xmu with npm")
        proc = subprocess.Popen(["npm", "install"], cwd=dest_dir)
        proc.wait()
        if proc.returncode != 0:
            _util.log_err(f"Installation of xmu failed with status code {proc.returncode}")
        xbstrap.base.try_unlink(tar_path)


do_prereqs.parser = main_subparsers.add_parser("prereqs")
do_prereqs.parser.add_argument("components", type=str, nargs="*")
do_prereqs.parser.set_defaults(_impl=do_prereqs)

# ----------------------------------------------------------------------------------------


def do_lsp(args):
    cfg = config_for_args(args)
    pkg = cfg.get_target_pkg(args.package)

    tool_pkgs = {cfg.get_tool_pkg(name) for name in pkg.tool_dependencies}
    tool_pkgs.update(cfg.get_tool_pkg(name) for name in args.extra_tools)

    def resolve_host_paths(x):
        return {
            "HOST_SOURCE_ROOT": os.path.abspath(cfg.source_root),
            "HOST_BUILD_ROOT": os.path.abspath(cfg.build_root),
        }.get(x, "@{}@".format(x))

    xbstrap.base.run_program(
        cfg,
        "build",
        pkg.build,
        [xbstrap.base.replace_at_vars(x, resolve_host_paths) for x in args.lsp_program],
        tool_pkgs=tool_pkgs,
        workdir="@THIS_SOURCE_DIR@",
        for_package=True,
    )


do_lsp.parser = main_subparsers.add_parser(
    "lsp",
    formatter_class=argparse.RawDescriptionHelpFormatter,
    description="""
Invokes an LSP server inside the build environment for a given package.

Example:
    # generate a compile_commands.json
    xbstrap -C ../../build lsp managarm-system -- \\
        ln -s @THIS_BUILD_DIR@/compile_commands.json

    # tell your editor to invoke this
    xbstrap -C ../../build lsp managarm-system -- \\
        clangd -background-index \\
        --path-mappings \\
        @HOST_BUILD_ROOT@=@BUILD_ROOT@,@HOST_SOURCE_ROOT@=@SOURCE_ROOT@
""".strip(),
)
do_lsp.parser.add_argument(
    "--extra-tools",
    type=str,
    nargs="+",
    default=[],
    help="extra tools to add to the lsp environment",
)
do_lsp.parser.add_argument("package", type=str, help="xbstrap package to run lsp for")
do_lsp.parser.add_argument("lsp_program", type=str, help="LSP server and arguments", nargs="+")
do_lsp.parser.set_defaults(_impl=do_lsp)

# ----------------------------------------------------------------------------------------


def do_maintainer(args):
    cfg = config_for_args(args)
    xmu_dir = os.path.join(_util.find_home(), "bin", "xmu")
    if not os.access(os.path.join(xmu_dir, "xmu.js"), os.F_OK):
        _util.log_err("The maintainer utilities are not installed.")
        _util.log_info("Try running `xbstrap prereqs xmu` to install them.")
        return
    proc = subprocess.Popen(
        [os.path.join(xmu_dir, "xmu.js")] + args.args, cwd=os.path.abspath(cfg.source_root)
    )
    proc.wait()
    if proc.returncode != 0:
        _util.log_err(f"xmu returned with status {proc.returncode}")


do_maintainer.parser = main_subparsers.add_parser("maintainer")
do_maintainer.parser.add_argument("args", type=str, nargs="*")
do_maintainer.parser.set_defaults(_impl=do_maintainer)

# ----------------------------------------------------------------------------------------


def do_execute_manifest(args):
    if args.c is not None:
        manifest = yaml.load(args.c, Loader=xbstrap.base.global_yaml_loader)
    else:
        manifest = yaml.load(sys.stdin, Loader=xbstrap.base.global_yaml_loader)
    xbstrap.base.execute_manifest(manifest)


execute_manifest_parser = main_subparsers.add_parser("execute-manifest")
execute_manifest_parser.add_argument("-c", type=str)
execute_manifest_parser.set_defaults(_impl=do_execute_manifest)

# ----------------------------------------------------------------------------------------


def do_get_pkg_source(args):
    cfg = config_for_args(args)
    pkg = cfg.get_target_pkg(args.package)

    if not pkg:
        sys.exit(1)

    src = cfg.get_source(pkg.source)
    src_type = _vcs_utils.vcs_name(src)

    if src_type is None:
        sys.exit(2)

    print(src._this_yml[src_type])


get_pkg_source_parser = main_subparsers.add_parser("get-pkg-source")
get_pkg_source_parser.add_argument(
    "package", type=str, help="xbstrap package to get the source URL for, if available"
)
get_pkg_source_parser.set_defaults(_impl=do_get_pkg_source)


def do_execute_pack(args):
    with open(args.pack_args) as f:
        xbstrap.pack.execute_pack(json.load(f))


execute_pack_parser = main_subparsers.add_parser("execute-pack")
execute_pack_parser.add_argument("pack_args", type=str)
execute_pack_parser.set_defaults(_impl=do_execute_pack)


def main():
    args = main_parser.parse_args()

    colorama.init()

    if args.verbose:
        xbstrap.base.verbosity = True

    if not xbstrap.base.native_yaml_available:
        _util.log_warn(
            "Using pure Python YAML parser\n       : Install libyaml for improved performance"
        )

    try:
        if hasattr(args, "_impl"):
            args._impl(args)
        elif args.command == "init":
            do_init(args)
        elif args.command == "runtool":
            do_runtool(args)
        elif args.command == "fetch":
            do_fetch(args)
        elif args.command == "checkout":
            do_checkout(args)
        elif args.command == "patch":
            do_patch(args)
        elif args.command == "regenerate":
            do_regenerate(args)
        elif args.command == "configure-tool":
            do_configure_tool(args)
        elif args.command == "compile-tool":
            do_compile_tool(args)
        elif args.command == "install-tool":
            do_install_tool(args)
        elif args.command == "configure":
            do_configure(args)
        elif args.command == "build":
            do_build(args)
        elif args.command == "reproduce-build":
            do_reproduce_build(args)
        elif args.command == "pack":
            do_pack(args)
        elif args.command == "reproduce-pack":
            do_reproduce_pack(args)
        elif args.command == "archive-tool":
            do_archive_tool(args)
        elif args.command == "archive":
            do_archive(args)
        elif args.command == "download":
            do_download(args)
        elif args.command == "install":
            do_install(args)
        elif args.command == "list-tools":
            do_list_tools(args)
        elif args.command == "list-pkgs":
            do_list_pkgs(args)
        elif args.command == "list-srcs":
            do_list_srcs(args)
        elif args.command == "run":
            do_run_task(args)
        elif args.command == "lsp":
            do_lsp(args)
        elif args.command == "maintainer":
            do_maintainer(args)
        else:
            main_parser.print_help()
    except (
        xbstrap.base.ExecutionFailureError,
        xbstrap.base.PlanFailureError,
        xbstrap.exceptions.GenericError,
    ) as e:
        _util.log_err(e)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(1)
