(() => {
	window.glass_factory = window.glass_factory || {};

	const MIN_ZOOM = 0.25;
	const MAX_ZOOM = 4.0;
	const ZOOM_STEP = 0.25;

	function clampZoom(scale) {
		const num = Number(scale);
		if (!Number.isFinite(num)) return 1.0;
		const rounded = Math.round(num * 100) / 100;
		return Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, rounded));
	}

	function computeFitZoom(viewportWidth, viewportHeight, baseWidth, baseHeight, padding = 24) {
		const bw = Number(baseWidth) || 0;
		const bh = Number(baseHeight) || 0;
		if (bw <= 0 || bh <= 0) return 1.0;
		const vw = Math.max((Number(viewportWidth) || 0) - padding, 160);
		const vh = Math.max((Number(viewportHeight) || 0) - padding, 160);
		const ratio = Math.min(vw / bw, vh / bh);
		return clampZoom(ratio);
	}

	function bindOpt2Interactions(root, report) {
		if (!root || !root.length) return null;

		const state = {
			scale: 1.0,
			mode: "fit", // "fit" | "manual"
			activeSheet: null,
		};

		const tabs = root.find(".gf-lv-tab");
		const cards = root.find(".gf-lv-sheet-card");
		const zoomLabel = root.find("[data-zoom-label]");
		const zoomOutBtn = root.find('[data-zoom-action="out"]');
		const zoomInBtn = root.find('[data-zoom-action="in"]');

		const getActiveCard = () => {
			if (state.activeSheet) {
				const targeted = cards.filter(`[data-sheet-card="${state.activeSheet}"]`);
				if (targeted.length) return targeted;
			}
			const visible = cards.filter(":visible");
			return visible.length ? visible.first() : cards.first();
		};

		const clearHighlights = () => {
			root.find(".gf-piece rect").css("stroke-width", "1.0");
			root.find(".gf-cut").removeClass("is-highlighted");
			root.find(".gf-cut-parent-highlight").css("display", "none");
			root.find(".gf-cut-row").removeClass("is-selected");
			if (report && report.$report) {
				report.$report.find(".dt-row").css("background", "");
			}
		};

		const updateZoomControls = () => {
			const pct = `${Math.round(state.scale * 100)}%`;
			if (zoomLabel.length) zoomLabel.text(pct);
			const atMin = state.scale <= MIN_ZOOM + 1e-6;
			const atMax = state.scale >= MAX_ZOOM - 1e-6;
			if (zoomOutBtn.length) {
				zoomOutBtn.prop("disabled", atMin);
				zoomOutBtn.attr("title", atMin ? `Minimum zoom reached (${Math.round(MIN_ZOOM * 100)}%)` : "Zoom out");
			}
			if (zoomInBtn.length) {
				zoomInBtn.prop("disabled", atMax);
				zoomInBtn.attr("title", atMax ? `Maximum zoom reached (${Math.round(MAX_ZOOM * 100)}%)` : "Zoom in");
			}
		};

		const applyZoom = (scale, { mode = "manual" } = {}) => {
			state.scale = clampZoom(scale);
			state.mode = mode;
			if (report) report._zoom_scale = state.scale;
			const activeCard = getActiveCard();
			activeCard.find(".gf-sheet-svg").each((_, el) => {
				const $svg = $(el);
				const baseW = parseFloat($svg.attr("data-base-width")) || parseFloat($svg.attr("width")) || 960;
				const baseH = parseFloat($svg.attr("data-base-height")) || parseFloat($svg.attr("height")) || 480;
				$svg.css({
					width: `${Math.round(baseW * state.scale)}px`,
					height: `${Math.round(baseH * state.scale)}px`,
					transform: "none",
				});
			});
			updateZoomControls();
			return state.scale;
		};

		const fitActiveSheet = () => {
			const activeCard = getActiveCard();
			const viewport = activeCard.find(".gf-lv-viewport");
			const svg = activeCard.find(".gf-sheet-svg").first();
			if (!svg.length) {
				return applyZoom(1.0, { mode: "fit" });
			}
			const baseW = parseFloat(svg.attr("data-base-width")) || parseFloat(svg.attr("width")) || 960;
			const baseH = parseFloat(svg.attr("data-base-height")) || parseFloat(svg.attr("height")) || 480;
			const vpEl = viewport.get(0);
			const vpW = vpEl && vpEl.clientWidth ? vpEl.clientWidth : baseW + 24;
			const vpH = vpEl && vpEl.clientHeight ? vpEl.clientHeight : baseH + 24;
			const fitScale = computeFitZoom(vpW, vpH, baseW, baseH, 28);
			return applyZoom(fitScale, { mode: "fit" });
		};

		const resetView = () => {
			clearHighlights();
			const viewport = getActiveCard().find(".gf-lv-viewport");
			if (viewport.length) {
				viewport.scrollLeft(0);
				viewport.scrollTop(0);
			}
			return applyZoom(1.0, { mode: "manual" });
		};

		const highlightCut = (sheetId, seq) => {
			clearHighlights();
			if (!seq) return;
			const cutGroup = root.find(`.gf-cut[data-sheet-id="${sheetId}"][data-cut-seq="${seq}"]`);
			cutGroup.addClass("is-highlighted");
			cutGroup.find(".gf-cut-parent-highlight").css("display", "inline");
			root.find(`.gf-cut-row[data-sheet-id="${sheetId}"][data-cut-seq="${seq}"]`).addClass("is-selected");
		};

		if (cards.length) {
			const firstTab = tabs.first();
			state.activeSheet = (firstTab.length && firstTab.attr("data-target-sheet")) || cards.first().attr("data-sheet-card");
			if (cards.length > 1) {
				cards.hide().filter(`[data-sheet-card="${state.activeSheet}"]`).show();
			}
		}

		if (tabs.length) {
			tabs.off("click.gflv").on("click.gflv", function () {
				const target = $(this).attr("data-target-sheet");
				state.activeSheet = target;
				tabs.removeClass("is-active");
				$(this).addClass("is-active");
				clearHighlights();
				cards.hide().filter(`[data-sheet-card="${target}"]`).show();
				const vp = cards.filter(`[data-sheet-card="${target}"]`).find(".gf-lv-viewport");
				if (vp.length) {
					vp.scrollLeft(0);
					vp.scrollTop(0);
				}
				fitActiveSheet();
			});
		}

		root.find("[data-zoom-action]").off("click.gflv").on("click.gflv", function () {
			const action = $(this).attr("data-zoom-action");
			if (action === "in") applyZoom(state.scale + ZOOM_STEP, { mode: "manual" });
			else if (action === "out") applyZoom(state.scale - ZOOM_STEP, { mode: "manual" });
			else if (action === "fit") fitActiveSheet();
			else if (action === "reset") resetView();
		});

		root.find(".gf-piece").off("click.gflv").on("click.gflv", function () {
			const pid = $(this).attr("data-placement-id");
			clearHighlights();
			$(this).find("rect").css("stroke-width", "2.6");
			if (report && report.$report && pid) {
				report.$report.find(`.dt-row:contains("${pid}")`).css("background", "rgba(91,143,249,0.16)");
			}
		});

		root.find(".gf-cut-row").off("click.gflv").on("click.gflv", function () {
			const sheetId = $(this).attr("data-sheet-id");
			const seq = $(this).attr("data-cut-seq");
			highlightCut(sheetId, seq);
		});

		root.find(".gf-cut").off("click.gflv").on("click.gflv", function () {
			const sheetId = $(this).attr("data-sheet-id");
			const seq = $(this).attr("data-cut-seq");
			highlightCut(sheetId, seq);
		});

		// Drag-to-pan support inside scrollable viewport
		root.find(".gf-lv-viewport").each((_, vp) => {
			const $vp = $(vp);
			let dragging = false;
			let startX = 0;
			let startY = 0;
			let startScrollLeft = 0;
			let startScrollTop = 0;

			$vp.off(".gflvpan")
				.on("mousedown.gflvpan", (e) => {
					if (e.button !== 0) return;
					if ($(e.target).closest(".gf-piece, .gf-cut, button, a").length) return;
					dragging = true;
					startX = e.clientX;
					startY = e.clientY;
					startScrollLeft = vp.scrollLeft || 0;
					startScrollTop = vp.scrollTop || 0;
					$vp.addClass("is-panning");
				})
				.on("mousemove.gflvpan", (e) => {
					if (!dragging) return;
					vp.scrollLeft = startScrollLeft - (e.clientX - startX);
					vp.scrollTop = startScrollTop - (e.clientY - startY);
				})
				.on("mouseup.gflvpan mouseleave.gflvpan", () => {
					dragging = false;
					$vp.removeClass("is-panning");
				});
		});

		// Responsive resize re-fit when in Fit mode
		if (typeof window.addEventListener === "function") {
			if (report && report._gf_lv_resize_handler && typeof window.removeEventListener === "function") {
				window.removeEventListener("resize", report._gf_lv_resize_handler);
			}
			let resizeTimer = null;
			const onResize = () => {
				if (resizeTimer) clearTimeout(resizeTimer);
				resizeTimer = setTimeout(() => {
					if (state.mode === "fit") fitActiveSheet();
				}, 150);
			};
			if (report) report._gf_lv_resize_handler = onResize;
			window.addEventListener("resize", onResize);
		}

		fitActiveSheet();
		return { state, applyZoom, fitActiveSheet, resetView, highlightCut, clearHighlights };
	}

	window.glass_factory.layout_visualizer_ui = {
		MIN_ZOOM,
		MAX_ZOOM,
		ZOOM_STEP,
		clampZoom,
		computeFitZoom,
		bindOpt2Interactions,
	};
})();

frappe.query_reports["Layout Visualizer"] = {
	filters: [
		{
			fieldname: "cutting_job",
			label: __("Cutting Job"),
			fieldtype: "Link",
			options: "Cutting Job",
			reqd: 1,
			default:
				frappe.utils.get_url_arg("cutting_job") ||
				(frappe.route_options && frappe.route_options.cutting_job) ||
				"",
		},
		{
			fieldname: "cutting_plan",
			label: __("Cutting Plan Revision"),
			fieldtype: "Link",
			options: "Glass Cutting Plan",
			default:
				frappe.utils.get_url_arg("cutting_plan") ||
				(frappe.route_options && frappe.route_options.cutting_plan) ||
				"",
		},
	],

	onload(report) {
		report._layout_html = null;
		report._layout_node = null;
		report._zoom_scale = 1.0;

		const render_layout_html = (html) => {
			if (!html || !html.includes("lv-")) {
				return false;
			}

			report.hide_status();
			report.toggle_message(false);

			if (!report._layout_node) {
				report._layout_node = $('<div class="report-message layout-visualizer-message"></div>')
					.hide()
					.insertBefore(report.$report);
			}

			report._layout_node.html(html).show();
			if (window.glass_factory && window.glass_factory.layout_visualizer_ui) {
				report._lv_controller = window.glass_factory.layout_visualizer_ui.bindOpt2Interactions(
					report._layout_node,
					report
				);
			}
			report.$report.show();
			report.toggle_print_buttons(true);
			return true;
		};

		const origRefresh = report.refresh.bind(report);
		const origCall = frappe.call.bind(frappe);

		report.refresh = function (have_filters_changed) {
			report._layout_html = null;
			if (report._layout_node) {
				report._layout_node.hide().empty();
			}

			frappe.call = function (opts) {
				if (
					opts.method === "frappe.desk.query_report.run" &&
					opts.args?.report_name === "Layout Visualizer"
				) {
					const userCallback = opts.callback;
					opts.callback = function (response) {
						report._layout_html = response?.message?.message || null;
						return userCallback?.(response);
					};
				}
				return origCall(opts);
			};

			return origRefresh(have_filters_changed).finally(() => {
				frappe.call = origCall;
				render_layout_html(report._layout_html);
			});
		};

		const origToggleNothing = report.toggle_nothing_to_show.bind(report);
		report.toggle_nothing_to_show = function (flag) {
			if (flag && render_layout_html(report._layout_html)) {
				return;
			}
			origToggleNothing(flag);
		};

		report.page.add_inner_button(__("Print Layout"), () => {
			const wrapper =
				report._layout_node?.get(0) ||
				report.page.main.find(".report-message").get(0);
			if (!wrapper) {
				frappe.msgprint(__("Nothing to print yet."));
				return;
			}
			const win = window.open("", "_blank", "width=1100,height=800");
			win.document.write(`
				<html><head><title>${__("Cutting Layout")}</title>
				<style>
					body { font-family: Inter, system-ui, sans-serif; margin: 24px; color:#1f2d3d; }
					.lv-card { page-break-inside: avoid; margin-bottom: 18px; }
				</style>
				</head><body>${wrapper.innerHTML}</body></html>
			`);
			win.document.close();
			setTimeout(() => win.print(), 300);
		});
	},
};
