# opsipxeconfd is part of the device management solution opsi http://www.opsi.org
# Copyright (c) 2013-2025 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import re
from abc import abstractmethod
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from threading import Lock
from typing import Any, ClassVar, Literal, TypeVar

from jinja2 import Template
from jinja2.exceptions import UndefinedError
from opsi.crypt.hash import PasswordHashAlgorithm, PasswordHashFormat, get_password_hash_algorithm, hash_password
from opsi.logging import get_logger
from opsi.opsi.service.model.object import NetbootProduct, OpsiClient, OpsiDepotserver, ProductOnClient, ProductOnDepot

from opsipxeconfd import DEFAULT_PRODUCT_GRUB_CFG, GRUB_CFG_TEMPLATE, LEGACY_PXE_CONFIG_DIR, OPSI_PXE_DIR
from opsipxeconfd.service import get_service_connection

SHADOW_HASH_RE = re.compile(r"^\$([a-z0-9]){1,2}\$(.+)\$(.+)$")

logger = get_logger()

template_cache: dict[str, tuple[Path, float, str]] = {}
template_cache_lock: Lock = Lock()


def read_grub_cfg(pxe_config_template: str | None = None) -> str:
	pxe_config_template = pxe_config_template or ""
	template_path: Path | None = None
	with template_cache_lock:
		cache = template_cache.get(pxe_config_template)
		if cache:
			template_path, mtime, data = cache
			try:
				if template_path.stat().st_mtime == mtime:
					logger.info("Using cached grub config template file '%s'", template_path)
					return data
			except FileNotFoundError:
				pass

		if pxe_config_template:
			cfgs = (Path(OPSI_PXE_DIR) / pxe_config_template / "grub.cfg", Path(LEGACY_PXE_CONFIG_DIR) / pxe_config_template)
			for cfg in cfgs:
				if cfg.exists():
					template_path = cfg
					break

			if not template_path:
				logger.error("Grub config template files %r not found, using default template", ", ".join(str(cfg) for cfg in cfgs))

		if not template_path:
			template_path = Path(DEFAULT_PRODUCT_GRUB_CFG)

		if not template_path.exists():
			logger.error("Grub config template %r not found", template_path)
			return ""

		logger.info("Using grub config template file '%s'", template_path)

		data = template_path.read_text(encoding="utf-8")
		template_cache[pxe_config_template] = (template_path, template_path.stat().st_mtime, data)
		return data


CmdlineParamValue = list[str] | str | list[bool] | list[str | bool] | bool


def cmdline_param_to_string(name: str, values: CmdlineParamValue) -> str | None:
	values_ = [v for v in values] if isinstance(values, list) else [values]

	if values_ and isinstance(values_[0], bool):
		if values_[0]:
			return name
		return None

	vals = []
	for val in values_:
		if not val:
			continue
		val = str(val)
		if " " in val or "," in val or "$" in val:
			val = f'"{val}"'
		vals.append(val)
	if not vals:
		return None
	return f"{name}={','.join(vals)}"


@dataclass
class TemplateContextConfigState:
	id: str
	values: list[str | bool] = field(default_factory=list)
	_exists: bool = field(default=True, repr=False)

	@property
	def exists(self) -> bool:
		return self._exists

	@property
	def str_values(self) -> list[str]:
		return [str(v) for v in self.values]

	@property
	def bool_value(self) -> bool:
		return bool(self.value)

	@property
	def str_value(self) -> str:
		return str(self.value or "")

	@property
	def value(self) -> str | bool | None:
		if not self.values:
			return None
		if isinstance(self.values[0], bool):
			return self.values[0]
		return ",".join(str(v) for v in self.values)

	def __str__(self) -> str:
		if self.value is None:
			return ""
		return str(self.value)

	def __bool__(self) -> bool:
		if not self.exists:
			return False
		return bool(self.value)

	def password_hash(
		self, method: Literal["md5", "sha512", "pbkdf2-sha512"] = "sha512", format: Literal["shadow", "grub"] = "shadow"
	) -> str | None:
		value = self.value
		if not value or isinstance(value, bool):
			return None
		value = str(value)

		if format == "grub":
			if value.startswith("grub."):
				# Already hashed
				return value
		elif format == "shadow":
			try:
				alg = get_password_hash_algorithm(value)  # Validate hash format
			except ValueError:
				alg = None
			if alg:
				if alg == PasswordHashAlgorithm.MD5 and method == "md5":
					return value
				if alg == PasswordHashAlgorithm.SHA512 and method == "sha512":
					return value
				raise ValueError(f"Password is already hashed with method {alg}, but {method} is requested")

		return hash_password(password=value, algorithm=PasswordHashAlgorithm(method), format=PasswordHashFormat(format))


class TemplateContextProductPropertyState(TemplateContextConfigState):
	pass


T = TypeVar("T", bound="TemplateContextConfigState")


class TemplateContextStates(dict[str, T]):
	@abstractmethod
	def __missing__(self, config_id: str) -> T:
		pass

	def get_by_prefix(self, prefix: str) -> dict[str, T]:
		return {key: value for key, value in self.items() if key.startswith(prefix)}

	def cmdline(self, pattern: list[str] | str | None = None, remove_prefix: list[str] | str | None = None) -> str:
		"""
		Generate Linux command line parameters from states.
		Optionally filter states by patterns (fnmatch).
		"""
		pattern = [pattern] if isinstance(pattern, str) else pattern or []
		remove_prefix = [remove_prefix] if isinstance(remove_prefix, str) else remove_prefix or []

		cmdline = []
		for name, state in self.items():
			if pattern and not any(fnmatch(name, p) for p in pattern or []):
				continue
			if remove_prefix:
				for prefix in remove_prefix:
					name = name.removeprefix(prefix)
			string = cmdline_param_to_string(name, state.values)
			if string:
				cmdline.append(string)

		return " ".join(cmdline)


class TemplateContextConfigStates(TemplateContextStates[TemplateContextConfigState]):
	def __missing__(self, config_id: str) -> TemplateContextConfigState:
		return TemplateContextConfigState(id=config_id, _exists=False)


class TemplateContextProductPropertyStates(TemplateContextStates[TemplateContextProductPropertyState]):
	def __missing__(self, config_id: str) -> TemplateContextProductPropertyState:
		return TemplateContextProductPropertyState(id=config_id, _exists=False)


@dataclass
class TemplateContextGrub:
	_context: TemplateContext
	primary_menu_entries: list[str] = field(default_factory=list)

	def menu_entries(self, config_id: str | None = None) -> list[str]:
		entries = self.primary_menu_entries
		grub_cfg = read_grub_cfg()
		if grub_cfg:
			entries.append(grub_cfg)
		if config_id:
			entries.extend([str(entry) for entry in self._context.config_states[config_id].values if entry])
		return [Template(entry).render(self._context.context_args()) for entry in entries]


@dataclass
class TemplateContextOpsiLinuxBootimage:
	CMDLINE_PARAM_POSITION: ClassVar[dict[str, int]] = {
		"quiet": 1,
		"splash": 2,
		"loglevel": 3,
	}
	_context: TemplateContext
	additional_cmdline_params: dict[str, CmdlineParamValue] = field(default_factory=dict)

	def cmdline(
		self,
		additional_params: dict[str, CmdlineParamValue] | None = None,
		config_id_prefix: str | None = "netboot.linux-bootimage.cmdline",
	) -> str:
		"""
		Generate a Linux command line from config states starting with the given prefix.
		Additional command line parameters can be set in `additional_cmdline_params` and will override
		any config state with the same name.
		"""
		params: dict[str, CmdlineParamValue] = {}

		service = self._context.config_states["clientconfig.configserver.url"].str_value
		if service:
			if not service.endswith("/rpc"):
				# TODO: Is this still needed?
				service = f"{service.rstrip('/')}/rpc"
			params["service"] = service

		if self._context.host and isinstance(self._context.host, OpsiClient):
			hostname, domain = self._context.host.id.split(".", 1)
			params["host_id"] = self._context.host.id
			params["hn"] = hostname
			params["dn"] = domain
			hwaddr = self._context.host.getHardwareAddress()
			if hwaddr:
				params["macaddress"] = hwaddr

		if self._context.product:
			params["product"] = self._context.product.id

		if config_id_prefix:
			config_id_prefix = f"{config_id_prefix.rstrip('.')}."
			for key, config_state in self._context.config_states.get_by_prefix(config_id_prefix).items():
				param_name = key.removeprefix(config_id_prefix).lstrip(".")
				if param_name == "pwh":
					pw_hash = config_state.password_hash("sha512", "shadow")
					if pw_hash:
						params[param_name] = pw_hash.replace("$", r"\$")
					continue
				params[param_name] = config_state.values

		if self.additional_cmdline_params:
			params.update(self.additional_cmdline_params)
		if additional_params:
			params.update(additional_params)

		if params.get("splash") and "loglevel" in params:
			del params["loglevel"]

		cmdline = []
		for name in sorted(params, key=lambda param: self.CMDLINE_PARAM_POSITION.get(param.split("=", 1)[0], 99)):
			string = cmdline_param_to_string(name, params[name])
			if string:
				cmdline.append(string)
		return " ".join(cmdline)


@dataclass
class TemplateContextProduct:
	_context: TemplateContext
	_product: NetbootProduct

	def __getattr__(self, name: str) -> Any:
		return getattr(self._product, name)

	@property
	def product(self) -> NetbootProduct:
		return self._product

	def grub_cfg(self) -> str:
		logger.debug("Generating grub config for product '%s' (pxeConfigTemplate=%s)", self._product.id, self._product.pxeConfigTemplate)
		grub_cfg = self._product.pxeConfigTemplate or ""
		# Directly use the template if it contains newlines
		if "\n" in grub_cfg:
			logger.info("Using pxe config template directly from product '%s'", self._product.id)
			grub_cfg += "\n"
		else:
			pxe_config_template = grub_cfg if grub_cfg not in (None, "", "install3264", "install-x64") else ""
			if not pxe_config_template:
				logger.info("Using default grub config template file '%s' for product '%s'", DEFAULT_PRODUCT_GRUB_CFG, self._product.id)
			else:
				logger.info("Using pxe config template file '%s' from product '%s'", grub_cfg, self._product.id)
			grub_cfg = read_grub_cfg(pxe_config_template)

		try:
			context_args = self._context.context_args()
			grub_cfg = Template(grub_cfg).render(context_args)
		except UndefinedError as err:
			logger.error(
				"Error rendering grub config template for product '%s': %s\nTemplate:\n%s\nContext:\n%s",
				self._product.id,
				err,
				grub_cfg,
				context_args,
			)
			raise
		# Replace legacy placeholders
		hostname, domain = self._context.host.id.split(".", 1)
		grub_cfg = grub_cfg.replace("%fqdn%", self._context.host.id)
		grub_cfg = grub_cfg.replace("%host_id%", self._context.host.id)
		grub_cfg = grub_cfg.replace("%hostname%", hostname)
		grub_cfg = grub_cfg.replace("%domain%", domain)
		for property_name, state in self._context.product_property_states.items():
			grub_cfg = grub_cfg.replace(f"%{property_name}%", state.str_value)

		return grub_cfg


class TemplateContext:
	host: OpsiClient | OpsiDepotserver
	product: TemplateContextProduct | None
	product_on_depot: ProductOnDepot | None
	product_on_client: ProductOnClient | None
	product_property_states: TemplateContextProductPropertyStates
	config_states: TemplateContextConfigStates
	grub: TemplateContextGrub
	opsi_linux_bootimage: TemplateContextOpsiLinuxBootimage

	def __init__(
		self,
		host: OpsiClient | OpsiDepotserver,
		product_on_depot: ProductOnDepot | None = None,
		product_on_client: ProductOnClient | None = None,
		product: NetbootProduct | None = None,
	) -> None:
		self.host = host
		self.product = TemplateContextProduct(_context=self, _product=product) if product else None
		self.product_on_depot = product_on_depot
		self.product_on_client = product_on_client
		self.product_property_states = TemplateContextProductPropertyStates()
		self.config_states = TemplateContextConfigStates()
		self.grub = TemplateContextGrub(_context=self)
		self.opsi_linux_bootimage = TemplateContextOpsiLinuxBootimage(_context=self)

	def context_args(self) -> dict:
		return {attr: val for attr, val in self.__dict__.items() if not attr.startswith("_")}


def get_template_context(
	host: OpsiClient | OpsiDepotserver,
	product_on_depot: ProductOnDepot | None = None,
	product_on_client: ProductOnClient | None = None,
	product: NetbootProduct | None = None,
) -> TemplateContext:
	context = TemplateContext(
		host=host,
		product_on_depot=product_on_depot,
		product_on_client=product_on_client,
		product=product,
	)
	service = get_service_connection()
	context.config_states = TemplateContextConfigStates(
		{
			config_id: TemplateContextConfigState(id=config_id, values=values)
			for config_id, values in service.configState_getValues(  # ty: ignore[missing-attribute]
				config_ids=["clientconfig.configserver.url", "netboot.*"], object_ids=[host.id]
			)
			.get(host.id, {})
			.items()
		}
	)
	if product:
		context.product_property_states = TemplateContextProductPropertyStates(
			{
				product_property_id: TemplateContextProductPropertyState(id=product_property_id, values=values)
				for product_property_id, values in service.productPropertyState_getValues(  # ty: ignore[missing-attribute]
					product_ids=[product.id], object_ids=[host.id]
				)
				.get(host.id, {})
				.get(product.id, {})
				.items()
			}
		)
	return context


def render_grub_cfg(context: TemplateContext) -> str:
	template = Template(Path(GRUB_CFG_TEMPLATE).read_text())
	return template.render(context.context_args())
