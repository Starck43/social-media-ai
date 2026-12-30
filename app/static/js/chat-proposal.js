function chatProposal() {
    return {
        steps: [],
        saving: false,
        problem: '',

        editProposal(proposal) {
            this.problem = '';
            this.steps = proposal.steps.map(step => ({
                ...step,
                result_kind: step.result_kind || 'success',
                depends_on: [...(step.depends_on || [])],
            }));
            this.$refs.proposalDialog.showModal();
            this.$nextTick(() => this.$refs.proposalDialog.querySelector('.chat-proposal-steps').scrollTop = 0);
        },

        focusStep(index) {
            this.$nextTick(() => this.$refs.proposalDialog.querySelectorAll('[data-step-key]')[index]
                ?.querySelector('input:not([readonly])')?.focus());
        },

        addStep() {
            let number = this.steps.length + 1;
            while (this.steps.some(step => step.key === 'step' + number)) number++;
            this.steps.push({
                key: 'step' + number, title: '', output: '', result_kind: 'success',
                depends_on: [this.steps.at(-1).key],
            });
            this.focusStep(this.steps.length - 1);
        },

        removeStep(index) {
            const [removed] = this.steps.splice(index, 1);
            for (const step of this.steps) {
                step.depends_on = step.depends_on.filter(key => key !== removed.key);
            }
            this.focusStep(Math.min(index, this.steps.length - 1));
        },

        async saveProposal(intent, conversation, csrf, refresh) {
            if (this.saving) return;
            this.saving = true;
            this.problem = '';
            try {
                const response = await fetch('/web/chat/draft-proposal', {
                    method: 'POST',
                    headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'},
                    body: new URLSearchParams({_csrf: csrf, conversation, intent, steps: JSON.stringify(this.steps)}),
                });
                const data = await response.json();
                if (!response.ok || !data.revised) {
                    this.problem = typeof data.detail === 'string' ? data.detail : 'Не удалось изменить предложение.';
                    return;
                }
                this.$refs.proposalDialog.close();
                await refresh();
            } catch {
                this.problem = 'Обновите чат и проверьте текущее предложение.';
                if (!this.$refs.proposalDialog?.open) this.notice = this.problem;
            } finally {
                this.saving = false;
            }
        },
    };
}
