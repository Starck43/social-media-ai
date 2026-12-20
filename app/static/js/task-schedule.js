/* Shared visual schedule builder for task creation, automation wizard, and editing.
 * Only human-friendly schedule controls are shown; raw cron is generated automatically.
 */
(function installTaskScheduleBuilder() {
    const pad = (value) => String(value).padStart(2, "0");
    const toCron = (hour, minute, day, weekday) => `${Number(minute)} ${Number(hour)} ${day} * ${weekday}`;
    const intervalOptions = [1, 2, 3, 4, 6, 8, 12];
    const dowLabels = ["", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

    function expandDow(expr) {
        if (!expr || expr === "*") return null;
        const set = new Set();
        for (const rawPart of expr.split(",")) {
            const part = rawPart.trim();
            if (!part) return null;
            if (part.includes("-")) {
                const [sRaw, eRaw] = part.split("-", 2);
                if (!/^\d+$/.test(sRaw) || !/^\d+$/.test(eRaw)) return null;
                let s = Number(sRaw);
                let e = Number(eRaw);
                if (s < 0 || s > 7 || e < 0 || e > 7) return null;
                s = s === 0 ? 7 : s;
                e = e === 0 ? 7 : e;
                if (s <= e) {
                    for (let d = s; d <= e; d += 1) set.add(d);
                } else {
                    for (let d = s; d <= 7; d += 1) set.add(d);
                    for (let d = 1; d <= e; d += 1) set.add(d);
                }
            } else if (/^\d+$/.test(part)) {
                const val = Number(part);
                if (val < 0 || val > 7) return null;
                set.add(val === 0 ? 7 : val);
            } else {
                return null;
            }
        }
        return set.size ? Array.from(set).sort((a, b) => a - b) : null;
    }

    function formatDowCron(days) {
        const sorted = Array.from(new Set(days)).sort((a, b) => a - b);
        if (sorted.length === 5 && sorted.join(",") === "1,2,3,4,5") return "1-5";
        if (sorted.length === 7) return "*";
        return sorted.join(",");
    }

    function humanizeCron(cron) {
        const value = String(cron || "").trim();
        if (!value || value === "@once") return "Разово (по кнопке «Запустить»)";
        const parts = value.split(/\s+/);
        if (parts.length !== 5) return value;
        const [minute, hour, day, month, weekday] = parts;
        const interval = hour.match(/^\*\/(\d+)$/);
        if (minute === "0" && interval && day === "*" && month === "*" && weekday === "*") {
            return `Каждые ${interval[1]} ч`;
        }
        const hh = /^\d+$/.test(hour) ? pad(hour) : hour;
        const mm = /^\d+$/.test(minute) ? pad(minute) : minute;
        const clock = `${hh}:${mm}`;
        if (day === "*" && month === "*" && weekday === "*") {
            return `Ежедневно в ${clock}`;
        }
        if (day === "*" && month === "*" && weekday !== "*") {
            const expanded = expandDow(weekday);
            if (expanded) {
                const key = expanded.join(",");
                if (key === "1,2,3,4,5") return `По будням в ${clock}`;
                if (key === "6,7") return `По выходным в ${clock}`;
                if (key === "1,2,3,4,5,6,7") return `Ежедневно в ${clock}`;
                if (expanded.length === 1) return `Еженедельно (${dowLabels[expanded[0]]}) в ${clock}`;
                return `${expanded.map((d) => dowLabels[d]).join(", ")} в ${clock}`;
            }
        }
        if (/^\d+$/.test(day) && month === "*" && weekday === "*") {
            return `Ежемесячно ${Number(day)}-го в ${clock}`;
        }
        return value;
    }

    function parseCron(cron) {
        const rawCron = (cron || "").trim();
        if (!rawCron || rawCron === "@once") {
            return { isOnce: true, freq: "daily", time: "09:00", weekdays: [1, 2, 3, 4, 5], monthday: 1, everyHours: 6 };
        }
        const parts = rawCron.split(/\s+/);
        if (parts.length !== 5) return null;
        const [minute, hour, day, month, weekday] = parts;
        const hourNum = Number(hour);
        const minuteNum = Number(minute);
        const validClock = Number.isInteger(hourNum) && hourNum >= 0 && hourNum <= 23
            && Number.isInteger(minuteNum) && minuteNum >= 0 && minuteNum <= 59;
        const base = {
            isOnce: false,
            time: `${pad(validClock ? hourNum : 9)}:${pad(validClock ? minuteNum : 0)}`,
            weekdays: [1, 2, 3, 4, 5],
            monthday: 1,
            everyHours: 6,
        };
        if (validClock && day === "*" && month === "*" && weekday === "*") {
            return { ...base, freq: "daily" };
        }
        if (validClock && day === "*" && month === "*" && weekday !== "*") {
            const expanded = expandDow(weekday);
            if (expanded && expanded.length) {
                return { ...base, freq: "weekly", weekdays: expanded };
            }
        }
        if (validClock && /^\d+$/.test(day) && Number(day) >= 1 && Number(day) <= 31 && month === "*" && weekday === "*") {
            return { ...base, freq: "monthly", monthday: Number(day) };
        }
        const interval = hour.match(/^\*\/(\d+)$/);
        if (minute === "0" && interval && day === "*" && month === "*" && weekday === "*"
            && intervalOptions.includes(Number(interval[1]))) {
            return { ...base, freq: "interval", everyHours: Number(interval[1]) };
        }
        return null;
    }

    function notifyOnce(target) {
        if (target && typeof target.dispatchEvent === "function") {
            target.dispatchEvent(new CustomEvent("schedule-once", { detail: Boolean(this.isOnce), bubbles: true }));
        }
    }

    window.humanizeCron = humanizeCron;
    window.taskScheduleBuilder = function taskScheduleBuilder(initialCron = "", initialTimezone = "") {
        const parsed = parseCron(initialCron);
        return {
            originalCron: initialCron,
            rawCron: initialCron,
            timezone: initialTimezone || "",
            dirty: !initialCron,
            time: parsed?.time || "09:00",
            freq: parsed?.freq || "daily",
            isOnce: parsed?.isOnce ?? true,
            weekdays: parsed?.weekdays || [1, 2, 3, 4, 5],
            monthday: parsed?.monthday || 1,
            everyHours: parsed?.everyHours || 6,
            days: [
                { value: 1, label: "Пн" }, { value: 2, label: "Вт" }, { value: 3, label: "Ср" },
                { value: 4, label: "Чт" }, { value: 5, label: "Пт" }, { value: 6, label: "Сб" },
                { value: 7, label: "Вс" },
            ],
            intervalOptions,
            schedNotifyEl: null,
            notifyOnce() {
                notifyOnce.call(this, this.schedNotifyEl);
            },
            load(cron) {
                const value = cron || "";
                const parsedValue = parseCron(value);
                this.originalCron = value;
                this.rawCron = value;
                this.dirty = false;
                Object.assign(this, parsedValue || { isOnce: false, freq: "daily", time: "09:00", weekdays: [1, 2, 3, 4, 5], monthday: 1, everyHours: 6 });
                this.notifyOnce();
            },
            get cron() {
                if (!this.dirty && this.originalCron) return this.originalCron;
                if (this.isOnce) return "@once";
                const [hour, minute] = (this.time || "09:00").split(":");
                switch (this.freq) {
                    case "weekly":
                        return toCron(hour, minute, "*", formatDowCron(this.weekdays));
                    case "monthly":
                        return toCron(hour, minute, this.monthday, "*");
                    case "interval":
                        return `0 */${this.everyHours} * * *`;
                    default:
                        return toCron(hour, minute, "*", "*");
                }
            },
            get humanSummary() {
                const text = humanizeCron(this.cron);
                if (!this.isOnce && this.timezone) return `${text} · ${this.timezone}`;
                return text;
            },
            presetCron(key) {
                if (key === "daily") return toCron(9, 0, "*", "*");
                if (key === "weekdays") return toCron(9, 0, "*", "1-5");
                if (key === "weekly") return toCron(9, 0, "*", "1");
                if (key === "every_6_hours") return "0 */6 * * *";
                if (key === "once") return "@once";
                return null;
            },
            isPreset(key) {
                return this.cron === this.presetCron(key);
            },
            markChanged() {
                this.dirty = true;
            },
            applyPreset(key) {
                this.dirty = true;
                this.isOnce = false;
                if (key === "daily") {
                    this.freq = "daily";
                    this.time = "09:00";
                } else if (key === "weekdays") {
                    this.freq = "weekly";
                    this.time = "09:00";
                    this.weekdays = [1, 2, 3, 4, 5];
                } else if (key === "weekly") {
                    this.freq = "weekly";
                    this.time = "09:00";
                    this.weekdays = [1];
                } else if (key === "every_6_hours") {
                    this.freq = "interval";
                    this.everyHours = 6;
                } else if (key === "once") {
                    this.isOnce = true;
                }
                this.notifyOnce();
            },
            toggleDay(value) {
                this.dirty = true;
                const index = this.weekdays.indexOf(value);
                if (index === -1) this.weekdays.push(value);
                else this.weekdays.splice(index, 1);
                if (!this.weekdays.length) this.weekdays.push(value);
            },
        };
    };


    function bindScheduleBuilder(root) {
        if (!root || root.dataset.scheduleBound === "1") return;
        root.dataset.scheduleBound = "1";

        const initialCron = (root.dataset.initialCron || "@once").trim();
        const initialTz = (root.dataset.initialTimezone || "").trim();
        const state = window.taskScheduleBuilder(initialCron, initialTz);

        const presetBtns = Array.from(root.querySelectorAll("[data-sched-preset]"));
        const summaryEl = root.querySelector("[data-sched-summary]");
        const optionalPreview = root.querySelector("[data-hide-manual-preview]");
        const detailsEl = root.querySelector("[data-sched-details]");
        const freqSelect = root.querySelector("[data-sched-freq]");
        const timeWrap = root.querySelector("[data-sched-time-wrap]");
        const timeInput = root.querySelector("[data-sched-time]");
        const intervalWrap = root.querySelector("[data-sched-interval-wrap]");
        const intervalSelect = root.querySelector("[data-sched-interval]");
        const daysWrap = root.querySelector("[data-sched-days-wrap]");
        const dayBtns = Array.from(root.querySelectorAll("[data-sched-day]"));
        const monthdayWrap = root.querySelector("[data-sched-monthday-wrap]");
        const monthdaySelect = root.querySelector("[data-sched-monthday]");
        const tzInput = root.querySelector("[data-sched-tz-input]");

        const cronHidden = root.querySelector("[data-sched-cron]");
        const typeHidden = root.querySelector("[data-sched-type]");
        const legacyCronHidden = root.querySelector("[data-sched-legacy-cron]");
        const tzHidden = root.querySelector("[data-sched-tz]");

        function syncDOM(emitChange = false) {
            const cronVal = state.cron;
            const isOnce = state.isOnce;

            if (summaryEl) summaryEl.textContent = state.humanSummary;
            if (optionalPreview) optionalPreview.hidden = isOnce;
            if (detailsEl) detailsEl.hidden = isOnce;
            if (freqSelect) freqSelect.value = state.freq;
            if (timeWrap) timeWrap.hidden = state.freq === "interval";
            if (timeInput && document.activeElement !== timeInput) timeInput.value = state.time;
            if (intervalWrap) intervalWrap.hidden = state.freq !== "interval";
            if (intervalSelect) intervalSelect.value = String(state.everyHours);
            if (daysWrap) daysWrap.hidden = state.freq !== "weekly";
            if (monthdayWrap) monthdayWrap.hidden = state.freq !== "monthly";
            if (monthdaySelect) monthdaySelect.value = String(state.monthday);
            if (tzInput && document.activeElement !== tzInput) tzInput.value = state.timezone;

            for (const btn of presetBtns) {
                const active = state.isPreset(btn.dataset.schedPreset);
                btn.classList.toggle("is-active", active);
                btn.setAttribute("aria-pressed", active ? "true" : "false");
            }
            for (const btn of dayBtns) {
                const dayVal = Number(btn.dataset.schedDay);
                const active = state.weekdays.includes(dayVal);
                btn.classList.toggle("is-active", active);
                btn.setAttribute("aria-pressed", active ? "true" : "false");
            }

            if (cronHidden) cronHidden.value = cronVal;
            if (typeHidden) typeHidden.value = isOnce ? "once" : "cron";
            if (legacyCronHidden) legacyCronHidden.value = isOnce ? "" : cronVal;
            if (tzHidden) tzHidden.value = state.timezone;

            if (emitChange && cronHidden) {
                cronHidden.dispatchEvent(new Event("change", { bubbles: true }));
            }
        }

        for (const btn of presetBtns) {
            btn.addEventListener("click", () => {
                state.applyPreset(btn.dataset.schedPreset);
                syncDOM(true);
            });
        }
        freqSelect?.addEventListener("change", () => {
            state.dirty = true;
            state.isOnce = false;
            state.freq = freqSelect.value;
            syncDOM(true);
        });
        timeInput?.addEventListener("input", () => {
            state.dirty = true;
            state.isOnce = false;
            state.time = timeInput.value || "09:00";
            syncDOM(true);
        });
        intervalSelect?.addEventListener("change", () => {
            state.dirty = true;
            state.isOnce = false;
            state.everyHours = Number(intervalSelect.value) || 6;
            syncDOM(true);
        });
        for (const btn of dayBtns) {
            btn.addEventListener("click", () => {
                state.isOnce = false;
                state.freq = "weekly";
                state.toggleDay(Number(btn.dataset.schedDay));
                syncDOM(true);
            });
        }
        monthdaySelect?.addEventListener("change", () => {
            state.dirty = true;
            state.isOnce = false;
            state.monthday = Number(monthdaySelect.value) || 1;
            syncDOM(true);
        });
        tzInput?.addEventListener("input", () => {
            state.timezone = tzInput.value.trim();
            syncDOM(true);
        });

        syncDOM(false);
    }

    function initAllScheduleBuilders() {
        document.querySelectorAll("[data-schedule-builder]").forEach(bindScheduleBuilder);
    }

    window.initTaskScheduleBuilders = initAllScheduleBuilders;
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initAllScheduleBuilders);
    } else {
        initAllScheduleBuilders();
    }
})();
