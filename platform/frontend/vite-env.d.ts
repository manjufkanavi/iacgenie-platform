// SPDX-License-Identifier: MPL-2.0
/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_GEMINI_API_KEY: string
  readonly VITE_MISTRAL_API_KEY: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
