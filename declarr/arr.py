from declarr.utils import deep_unmerge
from declarr.utils import foldl
from typing import Callable
from pathlib import Path
from unittest.mock import patch
import time
import subprocess
import sys

import requests
from urllib3.util import Retry

import yaml
import json
from profilarr.importer.strategies.format import FormatStrategy
from profilarr.importer.strategies.profile import ProfileStrategy
import logging

from declarr.utils import (
    add_defaults,
    deep_merge,
    del_keys,
    map_values,
    pp,
    prettify,
    read_file,
    to_dict,
    trace,
    unique,
)

log = logging.getLogger(__name__)


class FormatCompiler:
    def __init__(self, cfg):
        self.cfg = cfg

        state_dir = self.cfg["declarr"]["stateDir"]
        self.data_dir = Path(state_dir) / "format_data"

        self.update_data()

    def update_data(self):
        git_repo = self.cfg["declarr"].get("formatDbRepo", "")
        git_branch = self.cfg["declarr"].get("formatDbBranch", "stable")

        if not git_repo:
            log.error("no format data source found")
            return

        if not self.data_dir.exists() or not any(self.data_dir.iterdir()):
            subprocess.run(
                ["git", "clone", git_repo, "-b", git_branch, self.data_dir],
                check=True,
            )
            return

        latest_mod_time = max(
            f.stat().st_mtime for f in self.data_dir.rglob("*") if f.is_file()
        )

        if time.time() - latest_mod_time > 10 * 60:
            subprocess.run(
                ["rm", "-rf", self.data_dir],
                check=True,
            )
            subprocess.run(
                ["git", "clone", git_repo, "-b", git_branch, self.data_dir],
                check=True,
            )

    def compile_formats(self, cfg):
        # use profilarr db as defaults
        def load_yaml(fp: str):
            file_type = None
            name = ""
            if fp.startswith("profile/"):
                file_type = "profile"
                # Strip prefix and .yml extension
                name = fp.removeprefix("profile/")
            elif fp.startswith("custom_format/"):
                file_type = "format"
                # Strip prefix and .yml extension
                name = fp.removeprefix("custom_format/")
            else:
                log.error("unexpected path")
                raise Exception("unexpected path")
            name = name.removesuffix(".yml")

            format_cfg = (
                cfg.get(
                    {
                        "format": "customFormat",
                        "profile": "qualityProfile",
                    }[file_type]
                ).get(name, {})
                or {}
            )

            defaults = "{}"
            pat = (
                self.data_dir
                / {
                    "profile": "profiles",
                    "format": "custom_formats",
                }[file_type]
                / f"{name}.yml"
            )

            try:
                defaults = read_file(pat)
            except FileNotFoundError:
                pass
            defaults = yaml.safe_load(defaults) or {}

            format_data = deep_merge(format_cfg, defaults)

            return {"name": name, **format_data}

        def load_regex_patterns():
            patterns = {}
            for file in (self.data_dir / "regex_patterns").iterdir():
                if not file.is_file():
                    continue

                try:
                    data = yaml.safe_load(read_file(file))
                    if data and "name" in data and "pattern" in data:
                        patterns[data["name"]] = data["pattern"]
                except Exception:
                    pass
            return patterns

        with (
            patch(
                "profilarr.importer.compiler.get_language_import_score",
                new=lambda *_, **__: -99999,
            ),
            patch(
                "profilarr.importer.compiler.is_format_in_renames",
                new=lambda *_, **__: False,
            ),
            patch("profilarr.importer.strategies.profile.load_yaml", new=load_yaml),
            patch("profilarr.importer.strategies.format.load_yaml", new=load_yaml),
            patch("profilarr.importer.utils.load_yaml", new=load_yaml),
            patch(
                "profilarr.importer.utils.load_regex_patterns",
                new=load_regex_patterns,
            ),
        ):
            server_cfg = {
                "type": cfg["declarr"]["type"],
                "arr_server": "http://localhost:8989",
                "api_key": "bafd0de9bc384a17881f27881a5c5e72",
                "import_as_unique": False,
            }

            compiled = ProfileStrategy(server_cfg).compile(
                cfg["qualityProfile"].keys(),
            )

            compiled["formats"] += FormatStrategy(server_cfg).compile(
                [] if cfg["customFormat"] is None else cfg["customFormat"].keys(),
            )["formats"]

        if cfg["customFormat"] is not None:
            cfg["customFormat"] = to_dict(
                compiled["formats"],
                "name",
            )
        if cfg["qualityProfile"] is not None:
            cfg["qualityProfile"] = to_dict(
                compiled["profiles"],
                "name",
            )

        return cfg


SECRET_HINTS = ("password", "apikey", "token", "secret", "cookie", "passkey", "username")
MASK = "********"


def _norm_fields(v):
    # [{"name": n, "value": x, ...}] -> {n: x}
    if (
        isinstance(v, list)
        and v
        and all(isinstance(i, dict) and "name" in i for i in v)
    ):
        return {i["name"]: i.get("value") for i in v}
    return v


def _eq(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_eq(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if a and all(isinstance(x, (int, str)) for x in a + b):
            return sorted(map(str, a)) == sorted(map(str, b))  # tags etc
        return len(a) == len(b) and all(_eq(x, y) for x, y in zip(a, b))
    return a == b


def _show(key, v):
    if any(h in key.lower() for h in SECRET_HINTS):
        return "<redacted>"
    s = json.dumps(v)
    return s if len(s) < 120 else s[:117] + "..."


def diff_resource(cur: dict, new: dict, prefix=""):
    """Human readable differences cur -> new. Never prints secret values."""
    out = []
    for k, nv in new.items():
        if k not in cur:
            if not prefix:
                continue  # not stored by the API (enable, indexerName ...): PUT ignores it
            if nv not in (None, [], {}, "", False, 0):
                out.append(f"+ {prefix}{k} = {_show(k, nv)}")
            continue
        cv = cur[k]
        if k == "fields":
            cv, nv = _norm_fields(cv), _norm_fields(nv)
        if isinstance(cv, dict) and isinstance(nv, dict):
            out += diff_resource(cv, nv, prefix + k + ".")
            continue
        if _eq(cv, nv):
            continue
        if cv == MASK:
            # can't verify a censored secret, a real value would be pushed
            out.append(f"? {prefix}{k}: censored in arr, unverifiable (would be set from config)")
            continue
        out.append(f"~ {prefix}{k}: {_show(k, cv)} -> {_show(k, nv)}")
    return out


class ArrSyncEngine:
    def __init__(self, cfg, format_data_source, dry_run=False):
        self.format_compiler = format_data_source

        meta_cfg = cfg["declarr"]
        self.cfg = cfg

        self.type = meta_cfg["type"]
        api_path = {
            "sonarr": "/api/v3",
            "radarr": "/api/v3",
            "lidarr": "/api/v1",
            "prowlarr": "/api/v1",
        }[self.type]
        self.base_url = meta_cfg["url"].strip("/")
        self.url = self.base_url + api_path

        adapter = requests.adapters.HTTPAdapter(
            max_retries=Retry(total=10, backoff_factor=0.1)
        )

        self.r = requests.Session()
        self.r.mount("http://", adapter)
        self.r.mount("https://", adapter)

        api_key = self.cfg["config"]["host"]["apiKey"]
        self.r.headers.update({"X-Api-Key": api_key})

        self.tag_map = {}
        self.tag_id_map = {}
        self.profile_map = {}

        self.deferred_deletes = []

        self.dry_run = dry_run
        self.changes = []
        self.notes = []
        self.fake_tags = {}

    def _base_req(self, name, f, path: str, body):
        body = {} if body is None else body

        if log.isEnabledFor(logging.DEBUG):
            log.debug(f"{name} {self.url}{path} {prettify(body)}")
        else:
            log.info(f"{name} {self.url}{path}")

        res = f(self.url + path, json=body)
        log.debug(f"=> {prettify(res.text)}")

        if res.status_code < 300:
            return res.json()

        # res.raise_for_status()

        raise Exception(
            f"{name} {self.url}{path} "
            f"{json.dumps(body, indent=2)} "
            f"{json.dumps(res.json(), indent=2) if res.text else '""'}"
            f": {res.status_code}"
        )

    def get(self, path: str, body=None):
        return self._base_req("get ", self.r.get, path, body)

    def post(self, path: str, body=None):
        if self.dry_run:
            name = (body or {}).get("name") or (body or {}).get("label") or (body or {}).get("path")
            self.changes.append(f"CREATE {path} {name!r}")
            if path == "/tag":
                self.fake_tags[(body or {})["label"]] = -1 - len(self.fake_tags)
            return {"id": -1}
        return self._base_req("post", self.r.post, path, body)

    def delete(self, path: str, body=None):
        if self.dry_run:
            try:
                cur = self.get(path)
                name = cur.get("name") or cur.get("label") or cur.get("path")
            except Exception:
                name = "?"
            self.changes.append(f"DELETE {path} {name!r}")
            return {}
        return self._base_req("del ", self.r.delete, path, body)

    def deferr_delete(self, path: str, body=None):
        self.deferred_deletes.append([path, body])

    def put(self, path: str, body=None):
        if self.dry_run:
            cur = self.get(path)
            diff = diff_resource(cur, body or {})
            if diff:
                name = cur.get("name") or path
                real = [d for d in diff if not d.startswith("?")]
                self.notes.extend(f"{path} {name!r}: {d}" for d in diff if d.startswith("?"))
                diff = real
            if diff:
                name = cur.get("name") or path
                self.changes.append(f"UPDATE {path} {name!r}:")
                self.changes.extend(f"    {d}" for d in diff)
            return body
        return self._base_req("put ", self.r.put, path, body)

    # def parse_schema(self, path: str):
    #     schemas = to_dict(self.get(path + "/schema"), "implementationName")

    def dump_resources(
        self,
        path: str,
        update: Callable[[str, dict], dict] = lambda k, v: v,
        key: str = "name",
    ):
        existing = to_dict(self.get(path), key)
        existing = map_values(existing, update)
        existing = map_values(existing, lambda k, v: del_keys(v, ["id"]))

        defaults = self.get(path + "/schema")

        return map_values(
            existing,
            lambda k, v: deep_unmerge(v, defaults),
        )

    # TODO: implement this
    """
    There are 3 lvls of dumps, each one tries to strip increasing info. With 
    the trade of that it may be less correct.

    verbose: full config, a static copy (really huge)
    normal: config is deduped against defaults, not equivalent if defaults change
    dense: additional fields are removed, may remove too much
    """

    def dump_contracts(
        self,
        path: str,
        update: Callable[[str, dict], dict] = lambda k, v: v,
        rm_fields: list[str] = [],
        rm_fields_dense: list[str] = [],
        scheme_key=["implementation", "implementation"],
        scheme_key_save=["implementation", "implementation"],
    ):
        existing = map_values(
            to_dict(self.get(path), "name"),
            lambda _, val: {
                **val,
                "fields": {v["name"]: v.get("value", None) for v in val["fields"]},
            },
        )

        existing = map_values(existing, update)
        existing = map_values(existing, lambda k, v: del_keys(v, ["id"]))

        defaults = map_values(
            to_dict(self.get(f"{path}/schema"), scheme_key[0]),
            lambda k, v: del_keys(
                {
                    **v,
                    "enable": True,
                    "fields": {v["name"]: v.get("value", None) for v in v["fields"]},
                },
                ["presets"],
            ),
        )

        config = {}
        for k, v in existing.items():
            x = {
                **v,
                # "name": k,
                "tags": [self.tag_id_map[i] for i in v.get("tags", [])],
            }
            x = deep_unmerge(x, defaults[v[scheme_key[1]]])

            # add the schema key
            # has to be after the deep_unmerge to prevent if from
            # getting removed
            # print(scheme_key_save[0], file=sys.stderr)
            # print(prettify(defaults[v[scheme_key[1]]]), file=sys.stderr)
            x[scheme_key_save[1]] = defaults[v[scheme_key[1]]][scheme_key_save[0]]

            x = del_keys(x, rm_fields)
            # enable when dense
            # x = del_keys(x, rm_fields_dense)

            config[k] = x

        return config

        # return map_values(
        #     existing,
        #     lambda k, v: del_keys(
        #         {
        #             # add the schema key
        #             # has to be after the deep_unmerge to prevent if from
        #             # getting removed
        #             scheme_key_save[1]: defaults[v[scheme_key[1]]][scheme_key_save[0]],
        #             **deep_unmerge(
        #                 {
        #                     **v,
        #                     "tags": [self.tag_id_map[i] for i in v.get("tags", [])],
        #                 },
        #                 defaults[v[scheme_key[1]]],
        #             ),
        #         },
        #         ["capabilities", "encoding", "added"],
        #     ),
        # )

    def dump(self):
        cfg = {}

        self.tag_id_map = {v["id"]: v["label"] for v in self.get("/tag")}

        cfg["downloadClient"] = self.dump_contracts("/downloadClient")
        if self.type in ("prowlarr",):
            cfg["appProfile"] = self.dump_resources("/appProfile")

            app_profile_map = {v["id"]: v["name"] for v in self.get("/appProfile")}
            cfg["indexer"] = self.dump_contracts(
                "/indexer",
                lambda k, v: {
                    **v,
                    "appProfileId": app_profile_map[v["appProfileId"]],
                },
                # NOTE: using definitionName to match instead
                rm_fields=["encoding", "added"],
                rm_fields_dense=["capabilities"],
                scheme_key=["definitionName", "definitionName"],
                scheme_key_save=["name", "indexerName"],
            )

            cfg["applications"] = self.dump_contracts("/applications")
            cfg["indexerProxy"] = self.dump_contracts("/indexerProxy")

        if self.type in ("sonarr", "radarr", "lidarr"):
            cfg["indexer"] = self.dump_contracts(
                "/indexer",
                # rm_fields=["encoding", "added"],
                # rm_fields_dense=["capabilities"],
                # scheme_key=["definitionName", "definitionName"],
                # scheme_key_save=["name", "indexerName"],
            )
            cfg["qualityDefinition"] = map_values(
                to_dict(self.get("/qualityDefinition"), "title"),
                lambda _, v: del_keys(
                    v,
                    ["id", "quality", "weight", "title"],
                ),
            )

        if self.type in ("sonarr", "radarr"):
            # NOTE: not dumping customFormats nor qualityProfiles
            #  since they are too much info, that is pretty ugly
            cfg["rootFolder"] = [v["path"] for v in self.get("/rootFolder")]

        if self.type == "lidarr":
            quality_profile_map = {
                v["id"]: v["name"]  #
                for v in self.get("/qualityprofile")
            }
            metadata_profile_map = {
                v["id"]: v["name"]  #
                for v in self.get("/metadataprofile")
            }

            cfg["rootFolder"] = map_values(
                to_dict(self.get("/rootFolder"), "name"),
                lambda k, v: del_keys(
                    {
                        **v,
                        "defaultTags": [self.tag_id_map[i] for i in v.get("tags", [])],
                        "defaultQualityProfileId": quality_profile_map[
                            v["defaultQualityProfileId"]
                        ],
                        "defaultMetadataProfileId": metadata_profile_map[
                            v["defaultMetadataProfileId"]
                        ],
                    },
                    ["id", "accessible", "freeSpace", "totalSpace"],
                ),
            )

        tags = []
        for k in [
            "downloadClient",
            "appProfile",
            "applications",
            "indexerProxy",
            "indexer",
        ]:
            for x in cfg.get(k, {}).values():
                tags += x.get("tags", [])

        cfg["tags"] = [t for t in self.tag_id_map.values() if t not in tags]

        cfg["config"] = {}

        CORE = ["host", "ui"]
        MEDIA = ["mediamanagement", "naming", "downloadclient"]
        for path in {
            "sonarr": CORE + MEDIA + ["indexer"],
            "radarr": CORE + MEDIA + ["indexer", "metadata"],
            "lidarr": CORE + MEDIA + ["metadataprovider"],
            "prowlarr": CORE + ["development"],
        }[self.type]:
            cfg["config"][path] = self.get(f"/config/{path}")

        return cfg

    def sync_tags(self):
        tags = self.cfg.get("tag", [])

        for k in ["indexer", "indexerProxy", "downloadClient", "applications"]:
            if k not in self.cfg:
                continue
            if self.cfg[k] is None:
                continue
            for y in self.cfg[k].values():
                tags += y.get("tags", [])

        if self.type == "lidarr":
            tags += sum(
                [x.get("defaultTags") for x in self.cfg["rootFolder"].values()],
                [],
            )

        tags = [tag.lower() for tag in unique(tags)]

        existing = [v["label"] for v in self.get("/tag")]
        for tag in tags:
            if tag not in existing:
                self.post("/tag", {"label": tag})

            # TODO: delete unused tags

        self.tag_map = {v["label"]: v["id"] for v in self.get("/tag")}
        self.tag_map.update(self.fake_tags)  # dry run only

    def sync_resources(
        self,
        path: str,
        cfg: None | dict,
        defaults: Callable[[str, dict], dict] = lambda k, v: v,
        allow_error=False,
        no_schema=False,
        key: str = "name",
    ):
        if cfg is None:
            return

        existing = to_dict(self.get(path), key)

        if not no_schema:
            schema = self.get(path + "/schema")
            cfg = map_values(
                cfg,
                lambda k, v: {
                    **schema,
                    **existing,
                    "name": k,
                    **v,
                },
            )
        else:
            cfg = map_values(
                cfg,
                lambda k, v: {
                    "name": k,
                    **v,
                },
            )

        cfg = map_values(cfg, defaults)

        for name, dat in existing.items():
            if name not in cfg:
                self.deferr_delete(f"{path}/{dat['id']}")

        for name, dat in cfg.items():
            try:
                if name in existing:
                    self.put(
                        f"{path}/{existing[name]['id']}",
                        {**existing[name], **dat},
                    )
                else:
                    self.post(path, dat)

            except Exception as e:
                if not allow_error:
                    raise e
                log.error(e)

    # format_fields
    # def serialise_fields(self, f):
    #     return

    # def fetch_defaults(self, path: str, key: str):
    #     return map_values(
    #         to_dict(self.get(f"{path}/schema"), key),
    #         # i don't know why but the arr clients always seem to delete the
    #         # "presets" key from the schema. (monkey see, monkey do)
    #         # https://github.com/Lidarr/Lidarr/blob/7277458721256b36ab6c248f5f3b34da94e4faf9/frontend/src/Utilities/State/getProviderState.js#L44
    #         lambda _, v: del_keys(
    #             {
    #                 **v,
    #                 "fields": {
    #                     v["name"]: v.get("value", None) for v in v.get("fields", [])
    #                 },
    #             },
    #             ["presets"] + ([] if "fields" in v else ["fields"]),
    #         ),
    #     )

    def sync_contracts(
        self,
        path: str,
        cfg: dict,
        defaults: Callable[[str, dict], dict] = lambda k, v: v,
        scheme_key=["implementation", "implementation"],
        # only_update=False,
    ):
        if cfg is None:
            return

        existing = map_values(
            to_dict(self.get(path), "name"),
            lambda _, val: {
                **val,
                "fields": {v["name"]: v.get("value", None) for v in val["fields"]},
            },
        )

        # TODO: validate config against schema
        # TODO: sane select options (convert string to the enum index)
        schema = map_values(
            to_dict(self.get(f"{path}/schema"), scheme_key[0]),
            # i don't know why but the arr clients always seem to delete the
            # "presets" key from the schema. (monkey see, monkey do)
            # https://github.com/Lidarr/Lidarr/blob/7277458721256b36ab6c248f5f3b34da94e4faf9/frontend/src/Utilities/State/getProviderState.js#L44
            lambda k, v: del_keys(
                {
                    **v,
                    "fields": {v["name"]: v.get("value", None) for v in v["fields"]},
                },
                ["presets"],
            ),
        )

        cfg = map_values(
            cfg,
            lambda k, v: foldl(
                deep_merge,
                [
                    v,
                    {
                        "name": k,
                        "enable": True,
                    },
                    existing.get(k, {}),
                    schema[v[scheme_key[1]]],
                ],
            ),
        )

        cfg = map_values(cfg, defaults)
        cfg = map_values(
            cfg,
            lambda name, obj: {
                **obj,
                "tags": [
                    self.tag_map[t.lower()] if isinstance(t, str) else t
                    for t in obj.get("tags", [])
                ],
                "fields": [
                    {"name": k} if v is None else {"name": k, "value": v}
                    for k, v in obj.get("fields", {}).items()
                ],
            },
        )

        for name, data in existing.items():
            if name not in cfg.keys():  # and not only_update:
                self.deferr_delete(f"{path}/{data['id']}")

        for name, data in cfg.items():
            if name in existing.keys():
                self.put(f"{path}/{existing[name]['id']}", data)
            # elif not only_update:
            else:
                self.post(path, data)
            # else:
            #     raise Exception(f"Cant create more instances of the {path} resource")

    def upsert_custom_formats(self, cfg):
        """customFormatSet: {name: {specifications: [{name, implementation, negate,
        required, fields: {value: regex}}], ...}}. Creates/updates only the named
        formats (needs no profilarr db) and never deletes others."""
        if not cfg:
            return
        existing = to_dict(self.get("/customformat"), "name")
        for name, body in cfg.items():
            cur = existing.get(name)
            cur_specs = to_dict(cur["specifications"], "name") if cur else {}
            specs = []
            for s in body.get("specifications", []):
                live = cur_specs.get(s["name"], {})
                want = s.get("fields", {})
                if isinstance(want, dict):
                    live_fields = live.get("fields") or [
                        {"name": k} for k in want
                    ]
                    fields = [
                        {**f, "value": want[f["name"]]}
                        if f["name"] in want
                        else f
                        for f in live_fields
                    ]
                else:
                    fields = want
                specs.append({**live, **s, "fields": fields})
            new = {"name": name, **body, "specifications": specs}
            if cur:
                self.put(f"/customformat/{cur['id']}", {**cur, **new})
            else:
                self.post("/customformat", new)

    def patch_quality_profiles(self, cfg):
        """qualityProfilePatch: {profileName: {formatScores: {formatName: score},
        <any other profile field, e.g. minFormatScore>}}. The profile must exist;
        only the listed fields/scores change, nothing is deleted."""
        if not cfg:
            return
        profiles = to_dict(self.get("/qualityprofile"), "name")
        formats = to_dict(self.get("/customformat"), "name")
        for name, patch in cfg.items():
            if name not in profiles:
                raise Exception(f"qualityProfilePatch: no profile named {name!r}")
            cur = profiles[name]
            patch = dict(patch)
            scores = patch.pop("formatScores", {})
            body = {**cur, **patch}
            if scores:
                items = [
                    {**i, "score": scores.get(i["name"], i["score"])}
                    for i in cur.get("formatItems", [])
                ]
                have = {i["name"] for i in items}
                for fname, score in scores.items():
                    if fname in have:
                        continue
                    if fname in formats:
                        items.append(
                            {"format": formats[fname]["id"], "name": fname, "score": score}
                        )
                    elif self.dry_run:
                        self.changes.append(
                            f"UPDATE /qualityprofile {name!r}: + formatItems[{fname!r}] = {score} (format would be created)"
                        )
                    else:
                        raise Exception(f"qualityProfilePatch: no custom format {fname!r}")
                body["formatItems"] = items
            self.put(f"/qualityprofile/{cur['id']}", body)

    def sync(self):
        log.debug(
            f"{self.cfg['declarr']['name']} cfg: {json.dumps(self.cfg, indent=2)}"
        )
        self.r.get(self.base_url + "/ping").raise_for_status()

        # TODO: add a strict mode where everything not declared is reset
        #  could be done via setting this to {} instead of None
        self.cfg = {
            "downloadClient": None,
            "appProfile": None,
            "applications": None,
            #
            "indexer": None,
            "indexerProxie": None,
            #
            "qualityDefinition": {},
            #
            "customFormat": None,
            "qualityProfile": None,
            # non-destructive alternatives to the profilarr-compiled keys above
            "customFormatSet": None,
            "qualityProfilePatch": None,
            #
            "rootFolder": None,
            #
            "importList": None,
            "notification": None,
            **self.cfg,
        }

        if self.type in ("sonarr", "radarr"):
            self.cfg = self.format_compiler.compile_formats(self.cfg)

        self.sync_tags()

        self.sync_contracts("/downloadClient", self.cfg["downloadClient"])

        # print(self.profile_map)
        if self.type in ("prowlarr",):
            self.sync_resources("/appprofile", self.cfg["appProfile"])

            profile_map = {
                v["name"]: v["id"]  #
                for v in self.get("/appprofile")  #
                if self.cfg["appProfile"] is None  #
                or v["name"] in self.cfg["appProfile"]
            }

            def gen_profile_id(v):
                avalible_ids = profile_map.values()

                # the default id is the first created appProfile that exists
                default_id = min(avalible_ids)

                if "appProfileId" not in v:
                    return default_id

                id = v["appProfileId"]
                if isinstance(id, int):
                    # reassign new id if indexers appProfile got deleted
                    # this should not happen
                    return id if id in avalible_ids else default_id

                return profile_map[id]

            # using custom attr "indexerName" to allow user to change the name
            # if indexer, but also select the real one based on the "real" name
            self.sync_contracts(
                "/indexer",
                self.cfg["indexer"],
                lambda k, v: {
                    **v,
                    "appProfileId": gen_profile_id(v),
                },
                scheme_key=["name", "indexerName"],
            )

            self.sync_contracts("/applications", self.cfg["applications"])

            self.sync_contracts("/indexerProxy", self.cfg["indexerProxy"])

        if self.type in ("sonarr", "radarr", "lidarr"):
            self.sync_contracts("/indexer", self.cfg["indexer"])

            qmap = to_dict(self.get("/qualityDefinition"), "title")

            for name, x in self.cfg["qualityDefinition"].items():
                self.put(
                    f"/qualityDefinition/{qmap[name]['id']}",
                    deep_merge(x, qmap[name]),
                )

            # self.sync_contracts(
            #     "/metadata",
            #     self.cfg["metadata"],
            #     only_update=True,
            # )

        if self.type in ("sonarr", "radarr"):
            self.sync_resources(
                "/customformat",
                self.cfg["customFormat"],
                no_schema=True,
                allow_error=True,
            )

            formats = self.get("/customformat")

            def gen_formats_items(v):
                id_score_map = to_dict(v["formatItems"], "name")
                return [
                    {
                        "name": d["name"],
                        "format": d["id"],
                        "score": id_score_map.get(
                            d["name"],
                            {"score": 0},
                        )["score"],
                    }  #
                    for d in formats
                ]

            self.sync_resources(
                "/qualityprofile",
                self.cfg["qualityProfile"],
                lambda k, v: {
                    **v,
                    "formatItems": gen_formats_items(v),
                },
                allow_error=True,
            )

            self.upsert_custom_formats(self.cfg["customFormatSet"])
            self.patch_quality_profiles(self.cfg["qualityProfilePatch"])

        if self.type in ("sonarr", "radarr") and self.cfg["rootFolder"] is not None:
            cfg = {v: {"path": v} for v in self.cfg.get("rootFolder", [])}

            path = "/rootFolder"

            existing = to_dict(self.get(path), "path")
            for name, data in existing.items():
                if name not in cfg.keys():
                    self.delete(f"{path}/{data['id']}")

            for name, data in cfg.items():
                if name not in existing.keys():
                    self.post(path, data)

        if self.type == "lidarr":
            # cfg = {
            #     v["path"]: {"name": k, **v}
            #     for k, v in self.cfg.get("rootFolder", {}).items()
            # }

            quality_profile_map = {
                v["name"]: v["id"]  #
                for v in self.get("/qualityprofile")
            }
            metadata_profile_map = {
                v["name"]: v["id"]  #
                for v in self.get("/metadataprofile")
            }

            self.sync_resources(
                "/rootFolder",
                self.cfg["rootFolder"],
                lambda k, v: {
                    **v,
                    # "name": k,
                    "defaultTags": [
                        self.tag_map[t.lower()] if isinstance(t, str) else t
                        for t in v.get("tags", [])
                    ],
                    "defaultQualityProfileId": quality_profile_map[
                        v["defaultQualityProfileId"]
                    ],
                    "defaultMetadataProfileId": metadata_profile_map[
                        v["defaultMetadataProfileId"]
                    ],
                },
                no_schema=True,
                # key="path",
            )

            # manual: config/metadataProvider

            # TODO:: custom formats and quality profiles for lidarr

        # FIXME: defaults are broken
        self.sync_contracts("/notification", self.cfg["notification"])

        # self.sync_contracts("/importlist", self.cfg["importList"])

        # /importlist can be both post to to update setting
        # and put to to create a new resource, bruh

        # TODO: /autoTagging

        for k, v in self.cfg["config"].items():
            self.put(
                f"/config/{k}",
                deep_merge(v, self.get(f"/config/{k}")),
            )

        for path, body in self.deferred_deletes:
            try:
                self.delete(path, body)
            except Exception:
                pass
