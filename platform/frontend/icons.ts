// SPDX-License-Identifier: MPL-2.0
/**
 * Icon mapping for frontend components.
 * Replaces placeholder `from ''` imports with actual lucide-react components.
 *
 * NOTE: values are component constructors — always render them as JSX
 * elements (e.g. <ICONS.SPINNER size={16} />), never as bare children
 * ({ICONS.SPINNER}), which triggers React error #31.
 */
import type { ComponentType } from 'react';
import {
    ChevronDown,
    ChevronUp,
    Folder,
    FolderOpen,
    FileText,
    Loader2,
    Settings,
    Check,
    Plus,
    FileCheck2,
    Box,
    Sparkles,
    Github,
    RefreshCw,
    GitBranch,
    Trash2,
    Clock,
    Rocket,
    Activity,
    Zap,
} from 'lucide-react';

export interface IconProps {
    className?: string;
    size?: number | string;
}

export const ICONS: Record<string, ComponentType<IconProps>> = {
    CHEVRON_DOWN: ChevronDown,
    CHEVRON_UP: ChevronUp,
    FOLDER_OPEN: FolderOpen,
    FOLDER_CLOSED: Folder,
    FILE_ICON: FileText,
    SPINNER: Loader2,
    GITHUB: Github,
    GIT: GitBranch,
    REDEPLOY: RefreshCw,
    TRASH: Trash2,
    SETTINGS: Settings,
    CHECK: Check,
    PLUS: Plus,
    GITHUB_PUSH: FileCheck2,
    AWS_LOGO: Sparkles,
    GCP_LOGO: Sparkles,
    AZURE_LOGO: Sparkles,
    EMPTY_BOX: Box,
    GENERATOR: Sparkles,
    AUDIT_LOG: FileText,
    DEPLOYMENTS: Rocket,
    CLOCK: Clock,
    STATUS: Activity,
    UPGRADE: Zap,
};