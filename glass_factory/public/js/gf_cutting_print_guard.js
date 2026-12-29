// OPT-2.3 Stale Print Preview Guard (strictly scoped to Cutting Job).
// Prevents Frappe PrintView from leaving a previously rendered Standard (or earlier format)
// document visible when switching Print Formats, when an eligibility/permission request fails,
// or when an out-of-order asynchronous response arrives after a newer selection.

(() => {
	window.glass_factory = window.glass_factory || {};

	const TARGET_DOCTYPE = "Cutting Job";

	function esc(val) {
		return String(val ?? "")
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
	}

	function buildLoadingHtml(formatName) {
		return `<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>
body { font-family: Inter, Arial, sans-serif; color: #475569; margin: 0; padding: 36px 24px; text-align: center; background: #f8fafc; }
.gf-print-loading { display: inline-block; padding: 14px 22px; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 13px; }
</style></head>
<body><div class="gf-print-loading" data-gf-print-loading="1">Loading preview for <strong>${esc(formatName)}</strong>&hellip;</div></body>
</html>`;
	}

	function buildBlockedHtml({ docName, formatName, message }) {
		return `<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>
body { font-family: Inter, Arial, sans-serif; color: #0f172a; margin: 0; padding: 36px 24px; background: #f8fafc; }
.gf-blocked-card { max-width: 640px; margin: 0 auto; background: #ffffff; border: 2px solid #b91c1c; border-radius: 6px; padding: 24px 28px; }
.gf-blocked-badge { display: inline-block; background: #fef2f2; color: #b91c1c; border: 1px solid #fecaca; font-size: 11px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; padding: 4px 10px; border-radius: 4px; margin-bottom: 12px; }
h1 { font-size: 18px; margin: 0 0 8px; color: #7f1d1d; }
.meta { font-size: 12px; color: #475569; border-bottom: 1px solid #e2e8f0; padding-bottom: 10px; margin-bottom: 12px; }
p { font-size: 13px; line-height: 1.5; margin: 0 0 10px; }
.foot { font-size: 11px; color: #64748b; margin-top: 12px; }
</style></head>
<body>
<div class="gf-blocked-card" data-gf-print-blocked="1">
	<div class="gf-blocked-badge">PREVIEW UNAVAILABLE</div>
	<h1>Workshop documents are unavailable</h1>
	<div class="meta"><strong>Cutting Job:</strong> ${esc(docName)} &nbsp;|&nbsp; <strong>Format:</strong> ${esc(formatName)}</div>
	<p>${esc(message || "Approve and apply a valid cutting plan before printing.")}</p>
	<p class="foot">Previous preview content has been cleared so an incorrect document cannot be printed.</p>
</div>
</body>
</html>`;
	}

	function isCuttingJobPrintView(instance) {
		const doctype =
			(instance && instance.frm && (instance.frm.doctype || (instance.frm.doc && instance.frm.doc.doctype))) ||
			"";
		return doctype === TARGET_DOCTYPE;
	}

	function getTargetIframe(instance) {
		if (!instance || !instance.print_wrapper || typeof instance.print_wrapper.find !== "function") {
			return null;
		}
		const beta = instance.print_wrapper.find(".preview-beta-wrapper iframe");
		if (beta && beta.length) return beta;
		const std = instance.print_wrapper.find("iframe.print-format-container");
		return std && std.length ? std : null;
	}

	function setIframeSrcdoc(instance, html) {
		const iframe = getTargetIframe(instance);
		if (!iframe) return;
		if (typeof iframe.removeAttr === "function") {
			iframe.removeAttr("src");
		}
		if (typeof iframe.prop === "function") {
			iframe.prop("srcdoc", html);
		}
	}

	function extractServerMessage(err) {
		if (!err) return "";
		if (typeof err === "string") return err;
		if (err.responseJSON && err.responseJSON._server_messages) {
			try {
				const msgs = JSON.parse(err.responseJSON._server_messages);
				if (Array.isArray(msgs) && msgs.length) {
					const first = JSON.parse(msgs[0]);
					if (first && first.message) return String(first.message).replace(/<[^>]+>/g, "");
				}
			} catch (_e) {
				// ignore malformed server message JSON
			}
		}
		if (err.responseJSON && err.responseJSON.exception) {
			return String(err.responseJSON.exception).split("\n")[0];
		}
		return "";
	}

	function install(PrintViewClass) {
		if (!PrintViewClass || !PrintViewClass.prototype) return false;
		const proto = PrintViewClass.prototype;
		if (proto._gf_cutting_print_guard_installed) return true;
		proto._gf_cutting_print_guard_installed = true;

		const origPreview = proto.preview;
		const origGetPrintHtml = proto.get_print_html;
		const origRefresh = proto.refresh_print_format;

		if (typeof origRefresh === "function") {
			proto.refresh_print_format = function (...args) {
				if (isCuttingJobPrintView(this)) {
					this._gf_print_req_seq = (this._gf_print_req_seq || 0) + 1;
					this._gf_preview_blocked = false;
					setIframeSrcdoc(this, buildLoadingHtml(this.selected_format ? this.selected_format() : ""));
				}
				return origRefresh.apply(this, args);
			};
		}

		if (typeof origPreview === "function") {
			proto.preview = function (...args) {
				if (isCuttingJobPrintView(this)) {
					setIframeSrcdoc(this, buildLoadingHtml(this.selected_format ? this.selected_format() : ""));
				}
				return origPreview.apply(this, args);
			};
		}

		if (typeof origGetPrintHtml === "function") {
			proto.get_print_html = function (callback) {
				if (!isCuttingJobPrintView(this)) {
					return origGetPrintHtml.call(this, callback);
				}

				const printFormat = this.get_print_format ? this.get_print_format() : {};
				if (printFormat && printFormat.raw_printing) {
					return origGetPrintHtml.call(this, callback);
				}

				if (this._req && typeof this._req.abort === "function") {
					this._req.abort();
				}

				const seq = (this._gf_print_req_seq || 0) + 1;
				this._gf_print_req_seq = seq;
				this._gf_preview_blocked = false;

				const formatName = this.selected_format ? this.selected_format() : "Standard";
				const docName = (this.frm && (this.frm.docname || (this.frm.doc && this.frm.doc.name))) || "";
				setIframeSrcdoc(this, buildLoadingHtml(formatName));

				const showBlocked = (msg) => {
					if (this._gf_print_req_seq !== seq) return;
					this._gf_preview_blocked = true;
					setIframeSrcdoc(
						this,
						buildBlockedHtml({
							docName,
							formatName,
							message: msg || "Workshop documents are unavailable. Approve and apply a valid cutting plan before printing.",
						})
					);
				};

				this._req = frappe.call({
					method: "frappe.www.printview.get_html_and_style",
					args: {
						doc: this.frm.doc,
						print_format: formatName,
						no_letterhead: this.with_letterhead && !this.with_letterhead() ? 1 : 0,
						letterhead: this.get_letterhead ? this.get_letterhead() : undefined,
						style: this.get_print_style ? this.get_print_style() || undefined : undefined,
						settings: this.get_print_settings_param ? this.get_print_settings_param() : {},
						_lang: this.lang_code,
					},
					callback: (r) => {
						if (this._gf_print_req_seq !== seq) return;
						if (!r || r.exc) {
							showBlocked(extractServerMessage(r));
							return;
						}
						this._gf_preview_blocked = false;
						if (typeof callback === "function") {
							callback(r.message);
						}
					},
					error: (err) => {
						showBlocked(extractServerMessage(err));
					},
				});
			};
		}

		return true;
	}

	function tryAutoInstall() {
		if (window.frappe && frappe.ui && frappe.ui.form && frappe.ui.form.PrintView) {
			install(frappe.ui.form.PrintView);
			return true;
		}
		return false;
	}

	window.glass_factory.cutting_print_guard = {
		install,
		buildLoadingHtml,
		buildBlockedHtml,
		isCuttingJobPrintView,
	};

	if (typeof window !== "undefined") {
		tryAutoInstall();
		if (window.frappe && frappe.router && typeof frappe.router.on === "function") {
			frappe.router.on("change", () => tryAutoInstall());
		}
		if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
			document.addEventListener("page-change", () => tryAutoInstall());
		}
	}
})();
