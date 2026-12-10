# SPDX-License-Identifier: MPL-2.0
"""Curated architecture recipe catalog (EVOLUTION-PLAN F3.2).

PUBLIC SURFACE
--------------
:func:`load_catalog`        every shipped recipe, sorted by slug
:func:`get_recipe`          one recipe by slug (``None`` when absent)
:func:`list_variants`       variant descriptors for a recipe
:func:`render_variant`      validate params, expand ``@@`` tokens, return files
:func:`validate_params`     JSON-Schema-subset validation (pure Python)
:func:`apply_defaults`      normalized copy of params with defaults filled in
:func:`seed_database`       idempotent upsert of the catalog into ``recipes``

WHY THIS PACKAGE OWNS THE AGENT'S ACTION SPACE
----------------------------------------------
The Architect proposes by CHOOSING - recipe, variant, parameters - never by
writing HCL. That single rule is what makes a local 35B model deployable: the
hard engineering (IAM boundaries, subnet topology, encryption defaults) is
reviewed once, offline, in these template files, while the online task shrinks to
classification plus slot filling. It also makes proposals REPRODUCIBLE: identical
inputs render byte-identical artifacts, which is the precondition for meaningful
plan diffs, approvals and audits downstream (F3.3 - F3.6 consume the rendered
files and the normalized parameters, never a regenerated approximation).

IMPORT DISCIPLINE
-----------------
Importing this package pulls in nothing but the standard library. Neither the
FastAPI router nor the Celery worker should need a database driver, a cloud SDK
or a validation library merely to LOOK UP or RENDER a recipe.
"""

from services.architect.catalog import (
    BACKEND_ROOT,
    CATALOG_DIR,
    CatalogError,
    ParamValidationError,
    build_seed_statements,
    catalog_summary,
    discover_recipes,
    find_variant,
    get_recipe,
    list_variants,
    load_catalog,
    recipe_row_id,
    render_template,
    render_variant,
    seed_database,
    seed_database_async,
)
from services.architect.schema_utils import (
    SUPPORTED_TYPES,
    apply_defaults,
    iter_property_names,
    unsupported_keywords,
    validate_params,
)

__all__ = [
    "BACKEND_ROOT",
    "CATALOG_DIR",
    "CatalogError",
    "ParamValidationError",
    "SUPPORTED_TYPES",
    "apply_defaults",
    "build_seed_statements",
    "catalog_summary",
    "discover_recipes",
    "find_variant",
    "get_recipe",
    "iter_property_names",
    "list_variants",
    "load_catalog",
    "recipe_row_id",
    "render_template",
    "render_variant",
    "seed_database",
    "seed_database_async",
    "unsupported_keywords",
    "validate_params",
]
