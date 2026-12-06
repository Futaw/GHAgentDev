import '@testing-library/jest-dom/vitest'

// jsdom lacks the native modal methods exercised by the Viewer.
HTMLDialogElement.prototype.showModal ??= function () { this.open = true }
HTMLDialogElement.prototype.close ??= function () { this.open = false }
