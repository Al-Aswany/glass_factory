// Deterministic shared namespace bootstrap for Glass Factory (Frappe v16).
// Loaded first via glass_factory.bundle.js before any dependent modules or form scripts.

(function (global) {
	if (!global) {
		throw new Error("Glass Factory namespace requires a browser window object.");
	}

	if (typeof frappe !== "undefined" && typeof frappe.provide === "function") {
		frappe.provide("glass_factory");
	}

	const ns = (global.glass_factory = global.glass_factory || {});
	if (ns.__namespace_initialized) {
		return;
	}

	ns.__namespace_initialized = true;
	ns.__version = "uat2";
	ns.__modules = ns.__modules || {};

	ns.register_module = function (name, factory) {
		if (!name || typeof factory !== "function") {
			throw new Error("glass_factory.register_module requires a module name and factory function.");
		}
		if (ns.__modules[name] && ns[name] && ns[name].__initialized) {
			return ns[name];
		}
		const api = factory(ns[name] || {}) || ns[name] || {};
		api.__initialized = true;
		ns[name] = api;
		ns.__modules[name] = true;
		return api;
	};

	ns.require_module = function (name) {
		const mod = ns[name];
		if (!mod || !mod.__initialized) {
			throw new Error(
				"Glass Factory shared module 'glass_factory." +
					name +
					"' is not initialized. Ensure glass_factory.bundle.js is built and readable by nginx."
			);
		}
		return mod;
	};
})(typeof window !== "undefined" ? window : globalThis);
