(function (root) {
    "use strict";
    // Native input tokens and browser sink IDs are deliberately separate, transient namespaces.
    class CaptionAudioDevices {
        constructor(options) {
            this.options = options;
            this.media = options.media || navigator.mediaDevices;
            this.permissions = options.permissions || root.navigator?.permissions;
            this.inputs = [];
            this.input = "default";
            this.activeInput = null;
            this.output = "";
            this.outputLabel = "System/browser default";
            this.outputUnavailable = false;
            this.outputs = [];
            this.notice = "";
            this.status = "idle_blocked";
            this.session = null;
            this.revision = 0;
            this.outputBusy = false;
            this.checkingOutput = false;
            this.lastBlocked = false;
            this.choosingOutput = false;
            this.revealingOutputs = false;
            this.permissionCleanupFailed = false;
            this.refreshPending = false;
            this.refreshRevision = 0;
        }
        mount(document) {
            this.document = document;
            this.inputSelects = [...document.querySelectorAll("[data-native-input]")];
            this.outputSelects = [...document.querySelectorAll("[data-browser-output]")];
            this.inputSelects.forEach(select => select.addEventListener("change", () => {
                this.input = select.value;
                this.render();
            }));
            this.outputSelects.forEach(select => select.addEventListener("change", () => {
                this.setOutput(select.value);
            }));
            document.querySelectorAll("[data-refresh-audio-devices]").forEach(button => {
                button.addEventListener("click", () => this.refresh());
            });
            document.querySelectorAll("[data-choose-audio-output]").forEach(button => {
                button.hidden = !this.canRoute() || !this.media?.selectAudioOutput;
                button.addEventListener("click", () => this.chooseOutput());
            });
            document.querySelectorAll("[data-reveal-audio-outputs]").forEach(button => {
                button.addEventListener("click", () => this.revealOutputs());
            });
            this.media?.addEventListener?.("devicechange", () => {
                // The browser does not say which device changed. Silence an explicit
                // route immediately, before the replacement inventory can resolve.
                if (this.output && !this.outputBlocked) {
                    this.checkingOutput = true;
                    this.options.beforeOutputChange?.();
                    this.render();
                }
                this.refreshOutputs();
            });
            this.render();
            this.refreshOutputs();
        }
        canRoute() {
            return Boolean(this.options.canRoute());
        }
        get outputBlocked() {
            return this.outputBusy || this.choosingOutput || this.checkingOutput || this.outputUnavailable;
        }
        refresh() {
            this.options.send({type: "refresh_input_devices"});
            return this.refreshOutputs();
        }
        snapshot(data, status, session) {
            const changed = this.session !== null && this.session !== session;
            this.session = session;
            this.status = status;
            this.inputs = data?.available || [];
            this.input = data?.selected || "default";
            this.activeInput = data?.active_label || null;
            if (changed && (this.output || this.outputBusy || this.outputUnavailable)) this.setOutput("");
            this.render();
        }
        inventory(data) {
            this.inputs = data.available || [];
            this.activeInput = data.active_label || null;
            if (data.unavailable) this.notice = "Microphone list unavailable. Refresh devices before Start.";
            this.render();
        }
        updateStatus(status) {
            this.status = status;
            this.render();
        }
        invalidateOutput(message) {
            this.notice = message;
            if (!this.outputUnavailable) {
                this.outputUnavailable = true;
                this.options.unavailable();
            }
        }
        async refreshOutputs() {
            if (this.outputBusy || this.choosingOutput || this.revealingOutputs) {
                this.refreshPending = true;
                return;
            }
            const revision = ++this.refreshRevision;
            if (!this.media?.enumerateDevices) {
                if (this.output) this.invalidateOutput(this.notice || "Cannot verify speech output. Choose a usable output before unmuting.");
                else if (!this.notice) this.notice = "Output list unavailable. Use system/browser audio settings.";
                this.checkingOutput = false;
                this.render();
                return;
            }
            try {
                const devices = await this.media.enumerateDevices();
                if (revision !== this.refreshRevision) return;
                this.outputs = devices.filter(device => device.kind === "audiooutput" &&
                    device.deviceId && device.deviceId !== "default");
                if (this.output && !this.outputs.some(device => device.deviceId === this.output)) {
                    this.invalidateOutput("Selected speech output is unavailable. Choose a usable output before unmuting.");
                }
            } catch (_) {
                if (revision !== this.refreshRevision) return;
                if (this.output) this.invalidateOutput(this.notice || "Cannot verify speech output. Choose a usable output before unmuting.");
                else this.notice = "Output list unavailable. Check system/browser settings.";
            }
            this.checkingOutput = false;
            this.render();
        }
        async chooseOutput() {
            if (!this.canRoute() || !this.media?.selectAudioOutput || this.outputBusy || this.choosingOutput) return;
            const session = this.session;
            this.choosingOutput = true;
            ++this.refreshRevision;
            this.options.beforeOutputChange?.();
            this.render();
            try {
                // This is invoked directly by the chooser button, with user activation.
                const device = await this.media.selectAudioOutput();
                if (session !== this.session) return;
                if (!device?.deviceId) return;
                const id = device.deviceId === "default" ? "" : device.deviceId;
                if (id && !this.outputs.some(item => item.deviceId === id)) this.outputs.push(device);
                await this.setOutput(id, device.label);
            } catch (_) {
                this.notice = "Output selection was not granted. Current route is unchanged.";
            } finally {
                this.choosingOutput = false;
                this.checkingOutput = !!this.output;
                ++this.refreshRevision;
                this.refreshPending = false;
                this.render();
                this.refreshOutputs();
            }
        }
        async revealOutputs() {
            // Output discovery must never open a second microphone pipeline.
            this.notice = "Additional outputs require browser output-selection support. Use system/browser sound settings; no microphone was opened.";
            this.render();
        }
        async setOutput(id, label) {
            if (!this.canRoute()) {
                this.notice = "This browser uses system/browser default output. Change it in audio settings.";
                this.render();
                return false;
            }
            const revision = ++this.revision;
            ++this.refreshRevision;
            this.outputBusy = true;
            if (!this.choosingOutput) this.options.beforeOutputChange?.();
            this.render();
            try {
                const context = this.options.context();
                if (!context?.setSinkId) throw Error("Output routing unavailable");
                // Serialize changes so a slow older request cannot override a New Session reset.
                this.sinkQueue = (this.sinkQueue || Promise.resolve()).catch(() => {}).then(() => context.setSinkId(id));
                await this.sinkQueue;
                this.output = id;
                this.outputUnavailable = false;
                const device = this.outputs.find(item => item.deviceId === id);
                this.outputLabel = id ? label || device?.label || "Selected browser output" : "System/browser default";
                this.notice = revision === this.revision ? "" : "Changing speech output…";
                return true;
            } catch (_) {
                if (revision === this.revision) {
                    this.notice = "Output change failed. Current route is unchanged; check browser/system audio settings.";
                }
                return false;
            } finally {
                if (revision === this.revision) {
                    this.outputBusy = false;
                    this.checkingOutput = !!this.output;
                    this.refreshPending = false;
                    this.refreshOutputs();
                }
                this.render();
            }
        }
        fill(select, items, value, fallback) {
            select.replaceChildren();
            for (const item of items) {
                const option = this.document.createElement("option");
                option.value = item.id;
                option.textContent = item.label;
                select.append(option);
            }
            if (!items.some(item => item.id === value)) {
                const missing = this.document.createElement("option");
                missing.value = value;
                missing.textContent = fallback;
                select.append(missing);
            }
            select.value = value;
        }
        render() {
            if (this.lastBlocked !== this.outputBlocked) {
                this.lastBlocked = this.outputBlocked;
                this.options.outputStateChanged?.();
            }
            if (!this.document) return;
            const idle = ["idle_ready", "idle_blocked"].includes(this.status);
            this.inputSelects.forEach(select => {
                this.fill(select, [{id: "default", label: "System default microphone"}, ...this.inputs],
                    this.input, "Selected microphone unavailable — choose again");
                select.disabled = !idle;
            });
            this.outputSelects.forEach(select => {
                const items = [{id: "", label: "System/browser default output"}, ...this.outputs.map((device, index) =>
                    ({id: device.deviceId, label: device.label || "Permitted audio output " + (index + 1)}))];
                this.fill(select, items, this.output, "Selected output unavailable");
                if (this.outputUnavailable && items.some(item => item.id === this.output)) {
                    // Let the operator pick the same sink again if it reappears.
                    const prompt = this.document.createElement("option");
                    prompt.textContent = "Choose an output again";
                    prompt.disabled = true;
                    select.append(prompt);
                    prompt.selected = true;
                }
                select.disabled = !this.canRoute() || this.outputBusy || this.choosingOutput || this.revealingOutputs;
            });
            this.document.querySelectorAll("[data-choose-audio-output]").forEach(button => {
                button.disabled = this.outputBusy || this.choosingOutput;
            });
            this.document.querySelectorAll("[data-reveal-audio-outputs]").forEach(button => {
                button.hidden = true; // No microphone-permission fallback for output discovery.
                button.disabled = this.outputBusy || this.choosingOutput || this.revealingOutputs || this.permissionCleanupFailed;
            });
            this.document.querySelectorAll("[data-output-permission-hint]").forEach(element => {
                element.hidden = true;
            });
            this.document.querySelectorAll("[data-audio-device-status]").forEach(element => {
                const input = this.activeInput ? "Capture input: " + this.activeInput + ". " :
                    "Microphone changes apply on Start. ";
                const output = this.outputUnavailable ? "Selected speech output is unavailable. " :
                    this.canRoute() ? "Speech output: " + this.outputLabel + ". " :
                    "Speech uses system/browser default output; this browser cannot select an output here. ";
                const muted = this.options.mutedForOutput?.() && !this.outputBlocked
                    ? (idle ? " Speech stays muted. Unmute after Start when ready." :
                        " Speech stays muted. Unmute when ready.") : "";
                element.textContent = input + output + this.notice + muted;
            });
        }
    }
    root.CaptionAudioDevices = CaptionAudioDevices;
    if (typeof module !== "undefined" && module.exports) module.exports = CaptionAudioDevices;
})(typeof window !== "undefined" ? window : globalThis);
