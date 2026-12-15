// SPDX-License-Identifier: MPL-2.0
/**
 * Recipe Gallery (EVOLUTION-PLAN P5.6) - the browsable face of the F3.2
 * recipes catalog: community submission, moderation, ratings, version lineage
 * and one-click instantiation into an architect session.
 *
 * DESIGN NOTES
 * ------------
 * - FILTERS GO TO THE SERVER. Search/category/tag/sort/mine are query params
 *   on `GET /api/recipes`; narrowing a downloaded page client-side would be a
 *   lie about paging (same rule as the Drift Inbox).
 * - THREE TABS: Gallery (everything visible to me), My Recipes (mine in ANY
 *   moderation state - pending/rejected shown honestly), and Moderation (the
 *   pending queue, rendered only when the abilities answer permits it).
 * - DETAIL DRAWER: one recipe's full picture - description, tags, lineage,
 *   my vote, moderator controls - plus the INSTANTIATE CTA that rides the
 *   existing architect-session path (`POST /api/recipes/<id>/instantiate`).
 * - LOADING / ERROR / EMPTY are three different pictures. A failed query must
 *   never masquerade as "the gallery is empty".
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import toast from 'react-hot-toast';
import {
  AlertTriangle,
  ArrowRight,
  ChevronLeft,
  ChevronRight,
  Cloud,
  Database,
  Globe,
  Globe2,
  Hexagon,
  Lock,
  Plus,
  RefreshCw,
  Search,
  Server,
  ShieldCheck,
  Snowflake,
  Sparkles,
  Star,
  User,
  Users,
  X,
} from 'lucide-react';

import Badge from '../ui/Badge';
import Button from '../ui/Button';
import Card from '../ui/Card';
import Input from '../ui/Input';
import Modal from '../ui/Modal';
import Select from '../ui/Select';
import { Skeleton } from '../ui/Skeleton';
import Textarea from '../ui/Textarea';
import { useAbilities } from '../hooks/useAbilities';
import { useProjectStore } from '../store/useProjectStore';
import { recipeService } from '../services/recipeService';
import { providerBadgeClass } from '../utils/providerColors'; // P2-2 — shared provider color language
import type {
  GalleryRecipe,
  RecipeDetail,
  RecipeVisibility,
} from '../services/recipeService';

const PAGE_SIZE = 12;

// UX-R10 — category facet chips. Same visual family as the UX-R9 deployment
// filter chips; the ON state mirrors the page-tab active styling.
const CATEGORY_CHIP_BASE = 'inline-flex items-center rounded-full border px-3 py-1 text-xs font-semibold transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary';
const CATEGORY_CHIP_ON = 'border-brand-primary bg-brand-primary/10 text-brand-primary';
const CATEGORY_CHIP_OFF = 'border-slate-300 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700';

// PROVIDER/TAG COLOR CODING - one consistent palette for recipe categories,
// applied identically on gallery cards, the featured row and the drawer.
// Every hue ships a dark-mode counterpart so contrast never collapses.
const CATEGORY_BADGE_CLASSES: Record<string, string> = {
  compute: 'bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300',
  network: 'bg-purple-100 text-purple-700 dark:bg-purple-900/40 dark:text-purple-300',
  storage: 'bg-green-100 text-green-700 dark:bg-green-900/40 dark:text-green-300',
  security: 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300',
  database: 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300',
};
const CATEGORY_BADGE_FALLBACK = 'bg-slate-100 text-slate-700 dark:bg-slate-700 dark:text-slate-300';

// P2-2 — provider-named categories ('aws', 'gcp', 'azure', 'localstack') wear
// the SAME hue the rest of the platform gives that provider; everything else
// keeps its functional-category color, with a neutral fallback.
const categoryBadgeClass = (category: string | null | undefined): string => {
  const key = category?.trim().toLowerCase();
  if (!key) return CATEGORY_BADGE_FALLBACK;
  return (
    providerBadgeClass(key) ||
    CATEGORY_BADGE_CLASSES[key] ||
    CATEGORY_BADGE_FALLBACK
  );
};

const CategoryBadge: React.FC<{ category: string | null | undefined }> = ({ category }) => {
  if (!category) return null;
  return (
    <span
      data-testid={`recipe-category-badge-${category}`}
      className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold ${categoryBadgeClass(category)}`}
    >
      {category}
    </span>
  );
};

/**
 * DIAGRAM THUMBNAILS - real diagram rendering is out of scope for a gallery
 * tile, so each card wears a stylized placeholder: an infrastructure glyph
 * picked from the recipe's category/tags (AWS -> snowflake-ish, GCP -> cloud,
 * K8s -> hexagon, database/storage -> database, networking -> globe, else
 * server). Cheap to render, instantly scannable.
 */
function recipeThumbGlyph(recipe: GalleryRecipe): React.ReactNode {
  const haystack = [recipe.category, recipe.intent_class, ...(recipe.tags || [])]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  const iconClass = 'h-8 w-8 text-brand-primary/70';
  if (/snowflake|aws/.test(haystack)) return <Snowflake className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
  if (/gcp|google/.test(haystack)) return <Cloud className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
  if (/k8s|kubernetes/.test(haystack)) return <Hexagon className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
  if (/database|storage|rds|postgres|mysql|dynamo/.test(haystack)) return <Database className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
  if (/network|cdn|dns|gateway/.test(haystack)) return <Globe className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
  return <Server className={iconClass} aria-hidden="true" data-testid={`recipe-thumb-${recipe.id}`} />;
}

const RecipeDiagramThumb: React.FC<{ recipe: GalleryRecipe; badge?: React.ReactNode }> = ({ recipe, badge }) => (
  <div
    className="h-24 w-full bg-slate-50 dark:bg-slate-800 rounded-t-xl flex items-center justify-center relative"
    aria-hidden="true"
  >
    {/* Abstract infrastructure silhouette behind the glyph: cloud + boxes + lines. */}
    <svg className="absolute inset-0 h-full w-full text-slate-200 dark:text-slate-700" viewBox="0 0 200 96" preserveAspectRatio="none">
      <line x1="60" y1="30" x2="100" y2="60" stroke="currentColor" strokeWidth="1.5" />
      <line x1="140" y1="30" x2="100" y2="60" stroke="currentColor" strokeWidth="1.5" />
      <rect x="48" y="18" width="24" height="16" rx="3" fill="none" stroke="currentColor" strokeWidth="1.5" />
      <rect x="128" y="18" width="24" height="16" rx="3" fill="none" stroke="currentColor" strokeWidth="1.5" />
      <rect x="86" y="52" width="28" height="18" rx="3" fill="none" stroke="currentColor" strokeWidth="1.5" />
    </svg>
    <span className="relative z-10">{recipeThumbGlyph(recipe)}</span>
    {badge}
  </div>
);

type TabId = 'gallery' | 'mine' | 'moderation';

const VISIBILITY_META: Record<RecipeVisibility, { label: string; icon: React.ReactNode }> = {
  public: { label: 'Public', icon: <Globe2 className="h-3.5 w-3.5" /> },
  org: { label: 'Organization', icon: <Users className="h-3.5 w-3.5" /> },
  private: { label: 'Private', icon: <Lock className="h-3.5 w-3.5" /> },
};

function Stars({ value, onSelect, size = 'h-4 w-4' }: {
  value: number;
  onSelect?: (value: number) => void;
  size?: string;
}) {
  const rounded = Math.round(value);
  return (
    <span
      className="inline-flex items-center gap-0.5"
      data-testid="stars"
      role={onSelect ? undefined : 'img'}
      aria-label={onSelect ? undefined : `Rated ${rounded} out of 5`}
    >
      {[1, 2, 3, 4, 5].map((star) => {
        const glyph = (
          <Star
            className={`${size} ${star <= rounded ? 'text-amber-400 fill-amber-400' : 'text-slate-300 dark:text-slate-600'}`}
          />
        );
        if (!onSelect) {
          // DISPLAY-ONLY. The gallery CARD is itself a button, and a nested
          // <button> is invalid HTML (React warns, screen readers lose the
          // outer affordance) - so a read-only strip renders plain spans and
          // hands the whole rating to the wrapper's accessible name.
          return (
            <span key={star} aria-hidden="true" className="inline-flex">
              {glyph}
            </span>
          );
        }
        return (
          <button
            key={star}
            type="button"
            aria-label={`Rate ${star} star${star > 1 ? 's' : ''}`}
            onClick={() => onSelect(star)}
            className="cursor-pointer hover:scale-110 transition-transform"
          >
            {glyph}
          </button>
        );
      })}
    </span>
  );
}

function VisibilityBadge({ visibility }: { visibility: RecipeVisibility }) {
  const meta = VISIBILITY_META[visibility] ?? VISIBILITY_META.private;
  return (
    <Badge variant="neutral" className="inline-flex items-center gap-1">
      {meta.icon}
      {meta.label}
    </Badge>
  );
}

interface RecipeCardProps {
  recipe: GalleryRecipe;
  onOpen: (id: string) => void;
  onInstantiate: (id: string) => void;
  /** Quick-instantiate spinner state, keyed per card. */
  instantiating?: boolean;
  /** Featured row renders larger cards with a subtle brand gradient. */
  featured?: boolean;
  /** Corner badge for the featured row ('Top Rated' / 'Most Popular'). */
  badgeLabel?: string;
}

const RecipeCard: React.FC<RecipeCardProps> = ({
  recipe,
  onOpen,
  onInstantiate,
  instantiating = false,
  featured = false,
  badgeLabel,
}) => (
  <Card
    variant="interactive"
    padding="none"
    data-testid={`recipe-card-shell-${recipe.id}`}
    className={[
      'flex flex-col gap-0 cursor-pointer',
      // HOVER LIFT + INSTANTIATE CUE - the whole card answers the pointer and
      // lifts; the footer carries a visible instantiate affordance.
      'hover:-translate-y-1 hover:shadow-lg transition-all duration-200',
      'focus-within:ring-2 focus-within:ring-brand-primary',
      featured ? 'bg-gradient-to-br from-brand-primary/5 to-transparent' : '',
    ].join(' ')}
  >
    <RecipeDiagramThumb
      recipe={recipe}
      badge={
        badgeLabel ? (
          <span className="absolute top-2 right-2 z-10 inline-flex items-center gap-1 rounded-full bg-brand-primary px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-white shadow-sm">
            <Sparkles className="h-3 w-3" aria-hidden="true" />
            {badgeLabel}
          </span>
        ) : undefined
      }
    />
    <div className={`flex flex-col gap-2 flex-1 ${featured ? 'p-5' : 'p-4'}`}>
      <button
        type="button"
        data-testid={`recipe-card-${recipe.id}`}
        onClick={() => onOpen(recipe.id)}
        className="text-left flex flex-col gap-2 flex-1 rounded-md focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary"
      >
        <div className="flex items-start justify-between gap-2">
          <h3 className={`${featured ? 'text-base' : 'text-sm'} font-semibold text-slate-900 dark:text-slate-50 line-clamp-1`}>
            {recipe.title}
          </h3>
          <span className="text-xs text-slate-500 dark:text-slate-400 whitespace-nowrap">v{recipe.version}</span>
        </div>
        <p className="text-xs text-slate-500 dark:text-slate-400 line-clamp-2">
          {recipe.description || 'No description provided.'}
        </p>
        <div className="flex flex-wrap items-center gap-1.5">
          <VisibilityBadge visibility={recipe.visibility} />
          {/* UX-R10 — provider chip: who contributed the recipe. Custom span
              instead of <Badge> because Badge forces `capitalize`, which would
              mangle identifier casing. Hidden entirely when submitted_by is null. */}
          {recipe.submitted_by && (
            <span
              data-testid={`recipe-provider-chip-${recipe.id}`}
              className="inline-flex max-w-[140px] items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs font-medium text-slate-500 dark:border-slate-600 dark:bg-slate-700/50 dark:text-slate-300"
            >
              <User className="h-3 w-3 flex-shrink-0" aria-hidden="true" />
              <span className="truncate">by {recipe.submitted_by}</span>
            </span>
          )}
          {recipe.moderation_status !== 'approved' && (
            <Badge variant={recipe.moderation_status === 'pending' ? 'warning' : 'danger'}>
              {recipe.moderation_status}
            </Badge>
          )}
          <CategoryBadge category={recipe.category} />
          {(recipe.tags || []).slice(0, 3).map((tag) => (
            <span
              key={tag}
              className="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs font-medium text-slate-500 dark:border-slate-600 dark:bg-slate-700/50 dark:text-slate-300"
            >
              #{tag}
            </span>
          ))}
        </div>
        <div className="mt-auto flex items-center justify-between pt-1">
          <Stars value={Number(recipe.rating_avg) || 0} size={featured ? 'h-4 w-4' : 'h-3.5 w-3.5'} />
          <span className={`text-xs ${featured ? 'text-slate-700 dark:text-slate-200 font-semibold' : 'text-slate-500 dark:text-slate-400'}`}>
            {recipe.rating_count > 0
              ? `${Number(recipe.rating_avg).toFixed(1)} (${recipe.rating_count})`
              : 'Not rated yet'}
          </span>
        </div>
      </button>
      <div className="mt-auto flex items-center justify-between border-t border-slate-100 dark:border-slate-700 pt-2">
        <button
          type="button"
          data-testid={`recipe-instantiate-link-${recipe.id}`}
          disabled={instantiating}
          onClick={(event) => { event.stopPropagation(); onInstantiate(recipe.id); }}
          aria-label={`Instantiate recipe ${recipe.title}`}
          className="inline-flex items-center gap-1 rounded text-xs font-semibold text-brand-primary hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary disabled:opacity-50"
        >
          {instantiating ? 'Instantiating…' : 'Instantiate ->'}
          {!instantiating && <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />}
        </button>
        {featured && recipe.rating_count > 0 && (
          <span className="text-[10px] uppercase tracking-wide font-semibold text-amber-600 dark:text-amber-400">
            ★ Top pick
          </span>
        )}
      </div>
    </div>
  </Card>
);

const RecipeGalleryPage: React.FC = () => {
  const abilities = useAbilities();
  const currentProjectId = useProjectStore((state) => state.currentProjectId);
  const canModerate = abilities.can('recipe:moderate');

  const [tab, setTab] = useState<TabId>('gallery');
  const [items, setItems] = useState<GalleryRecipe[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [searchTerm, setSearchTerm] = useState('');
  const [queryText, setQueryText] = useState('');
  const [category, setCategory] = useState('');
  const [categories, setCategories] = useState<string[]>([]);
  const [sortBy, setSortBy] = useState<'recent' | 'rated' | 'title'>('recent');

  const [detail, setDetail] = useState<RecipeDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [lineage, setLineage] = useState<Array<GalleryRecipe & { relation: string }>>([]);
  const [instantiating, setInstantiating] = useState(false);
  const [instantiatingId, setInstantiatingId] = useState<string | null>(null);

  const [submitOpen, setSubmitOpen] = useState(false);
  const [submitBusy, setSubmitBusy] = useState(false);
  const [draft, setDraft] = useState({ title: '', description: '', category: '', tags: '', visibility: 'private' as RecipeVisibility });

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response =
        tab === 'moderation'
          ? await recipeService.listPending({ limit: PAGE_SIZE, offset })
          : await recipeService.listRecipes({
              q: queryText || undefined,
              category: category || undefined,
              sort: sortBy,
              mine: tab === 'mine' || undefined,
              limit: PAGE_SIZE,
              offset,
            });
      setItems(response.items);
      setTotal(response.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load recipes');
      setItems([]);
      setTotal(0);
    } finally {
      setLoading(false);
    }
  }, [tab, queryText, category, sortBy, offset]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    recipeService
      .listCategories()
      .then((response) => setCategories(response.categories || []))
      .catch(() => setCategories([]));
  }, []);

  const openDetail = useCallback(async (recipeId: string) => {
    setDetailLoading(true);
    setLineage([]);
    try {
      const [detailResponse, lineageResponse] = await Promise.all([
        recipeService.getRecipe(recipeId),
        recipeService.listVersions(recipeId).catch(() => ({ versions: [] })),
      ]);
      setDetail(detailResponse);
      setLineage(lineageResponse.versions || []);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not open recipe');
    } finally {
      setDetailLoading(false);
    }
  }, []);

  const closeDetail = useCallback(() => {
    setDetail(null);
    setLineage([]);
  }, []);

  const handleSearch = (event: React.FormEvent) => {
    event.preventDefault();
    setOffset(0);
    setQueryText(searchTerm.trim());
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!draft.title.trim()) {
      toast.error('A title is required');
      return;
    }
    setSubmitBusy(true);
    try {
      await recipeService.submitRecipe({
        title: draft.title.trim(),
        description: draft.description.trim(),
        category: draft.category.trim() || undefined,
        tags: draft.tags.split(',').map((tag) => tag.trim()).filter(Boolean),
        visibility: draft.visibility,
      });
      toast.success('Submission received - pending moderation');
      setSubmitOpen(false);
      setDraft({ title: '', description: '', category: '', tags: '', visibility: 'private' });
      setTab('mine');
      setOffset(0);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Submission failed');
    } finally {
      setSubmitBusy(false);
    }
  };

  const handleModerate = async (recipeId: string, decision: 'approve' | 'reject') => {
    try {
      await recipeService.moderateRecipe(recipeId, decision);
      toast.success(decision === 'approve' ? 'Recipe approved' : 'Recipe rejected');
      closeDetail();
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Moderation failed');
    }
  };

  const handleRate = async (value: number) => {
    if (!detail) return;
    try {
      const result = await recipeService.rateRecipe(detail.id, value);
      setDetail({ ...detail, my_rating: result.your_rating, rating_avg: result.rating_avg, rating_count: result.rating_count });
      toast.success(`Rated ${value}/5`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Rating failed');
    }
  };

  const handleWithdraw = async () => {
    if (!detail) return;
    try {
      const result = await recipeService.withdrawRate(detail.id);
      setDetail({ ...detail, my_rating: null, rating_avg: result.rating_avg, rating_count: result.rating_count });
      toast.success('Rating withdrawn');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not withdraw rating');
    }
  };

  const handleInstantiate = async () => {
    if (!detail) return;
    if (!currentProjectId) {
      toast.error('Select a project first - instantiation needs a target');
      return;
    }
    setInstantiating(true);
    try {
      const result = await recipeService.instantiateRecipe(detail.id, currentProjectId);
      toast.success(`Architect session ${result.session_id} created from "${detail.title}"`);
      closeDetail();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Instantiation failed');
    } finally {
      setInstantiating(false);
    }
  };

  /** FEATURED ROW / CARD FOOTER - one-click instantiate without opening the drawer. */
  const handleQuickInstantiate = async (recipeId: string) => {
    if (!currentProjectId) {
      toast.error('Select a project first - instantiation needs a target');
      return;
    }
    setInstantiatingId(recipeId);
    try {
      const result = await recipeService.instantiateRecipe(recipeId, currentProjectId);
      toast.success(`Architect session ${result.session_id} created`);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Instantiation failed');
    } finally {
      setInstantiatingId(null);
    }
  };

  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const tabs = useMemo(() => {
    const base: Array<{ id: TabId; label: string }> = [
      { id: 'gallery', label: 'Gallery' },
      { id: 'mine', label: 'My Recipes' },
    ];
    if (canModerate) base.push({ id: 'moderation', label: 'Moderation' });
    return base;
  }, [canModerate]);

  // FEATURED ROW - the top-rated three recipes from the CURRENT server page,
  // promoted above the main grid. Ties break on rating_count so a single 5-star
  // vote cannot leapfrog a well-tested recipe.
  const featured = useMemo(() => {
    if (tab === 'moderation') return [];
    return [...items]
      .sort((a, b) => {
        const diff = (Number(b.rating_avg) || 0) - (Number(a.rating_avg) || 0);
        return diff !== 0 ? diff : (b.rating_count || 0) - (a.rating_count || 0);
      })
      .slice(0, 3);
  }, [items, tab]);

  return (
    <div className="p-6 space-y-6" data-testid="recipe-gallery-page">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-900 dark:text-slate-50">Recipe Gallery</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Curated and community architecture recipes - browse, rate, and instantiate.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => void load()} aria-label="Reload recipes">
            <RefreshCw className="h-4 w-4 mr-1" /> Reload
          </Button>
          <Button size="sm" onClick={() => setSubmitOpen(true)}>
            <Plus className="h-4 w-4 mr-1" /> Submit Recipe
          </Button>
        </div>
      </header>

      <nav className="flex items-center gap-1 border-b border-slate-200 dark:border-slate-700" aria-label="Recipe gallery tabs">
        {tabs.map((entry) => (
          <button
            key={entry.id}
            type="button"
            data-testid={`tab-${entry.id}`}
            onClick={() => { setTab(entry.id); setOffset(0); }}
            className={`px-3 py-2 text-sm font-medium border-b-2 -mb-px transition-colors ${
              tab === entry.id
                ? 'border-brand-primary text-brand-primary'
                : 'border-transparent text-slate-500 hover:text-slate-700 dark:hover:text-slate-300'
            }`}
          >
            {entry.label}
          </button>
        ))}
      </nav>

      {tab !== 'moderation' && (
        <>
          <form onSubmit={handleSearch} className="flex flex-wrap items-end gap-3">
            <div className="flex-1 min-w-[200px]">
              <label htmlFor="recipe-search" className="block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1">Search</label>
              <div className="relative">
                <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
                <input
                  id="recipe-search"
                  value={searchTerm}
                  onChange={(event) => setSearchTerm(event.target.value)}
                  placeholder="Title or description..."
                  className="w-full pl-9 pr-3 py-2 text-sm rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100"
                />
              </div>
            </div>
            <Select
              id="recipe-sort"
              label=""
              value={sortBy}
              onChange={(event) => { setSortBy(event.target.value as typeof sortBy); setOffset(0); }}
            >
              <option value="recent">Most recent</option>
              <option value="rated">Highest rated</option>
              <option value="title">Title A-Z</option>
            </Select>
            <Button type="submit" variant="secondary" size="md">Search</Button>
          </form>

          {/* UX-R10 — the category facet as chips. Drives the SAME state and the
              SAME server query the retired select did (setCategory + offset reset);
              no new filtering feature, filters still go to the server. */}
          <div
            role="group"
            aria-label="Filter by category"
            data-testid="recipe-category-chips"
            className="flex flex-wrap items-center gap-2"
          >
            <button
              type="button"
              data-testid="recipe-category-chip-all"
              aria-pressed={category === ''}
              onClick={() => { setCategory(''); setOffset(0); }}
              className={`${CATEGORY_CHIP_BASE} ${category === '' ? CATEGORY_CHIP_ON : CATEGORY_CHIP_OFF}`}
            >
              All categories
            </button>
            {categories.map((name, index) => (
              <button
                key={name}
                type="button"
                data-testid={`recipe-category-chip-${index}`}
                aria-pressed={category === name}
                onClick={() => { setCategory(name); setOffset(0); }}
                className={`${CATEGORY_CHIP_BASE} ${category === name ? CATEGORY_CHIP_ON : CATEGORY_CHIP_OFF}`}
              >
                {name}
              </button>
            ))}
          </div>
        </>
      )}

      {error && (
        <div className="rounded-lg border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-900/20 p-4 flex items-start gap-3" role="alert">
          <AlertTriangle className="h-5 w-5 text-red-500 flex-shrink-0" />
          <div>
            <p className="text-sm font-semibold text-red-700 dark:text-red-300">Could not load recipes</p>
            <p className="text-xs text-red-600 dark:text-red-400">{error}</p>
            <Button variant="outline" size="sm" className="mt-2" onClick={() => void load()}>Retry</Button>
          </div>
        </div>
      )}

      {loading ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {Array.from({ length: 6 }).map((_, index) => (
            <Skeleton key={index} className="h-40 rounded-xl" />
          ))}
        </div>
      ) : !error && items.length === 0 ? (
        <Card className="p-10 text-center">
          <p className="text-sm font-medium text-slate-600 dark:text-slate-300">
            {tab === 'mine'
              ? 'You have not contributed any recipes yet.'
              : tab === 'moderation'
                ? 'The moderation queue is empty. Nothing awaits review.'
                : 'No recipes match. Try widening your filters - or submit the first one.'}
          </p>
        </Card>
      ) : (
        <>
          {featured.length > 0 && (
            <section aria-label="Featured Recipes" data-testid="featured-recipes" className="space-y-3">
              <h2 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wide text-slate-600 dark:text-slate-300">
                <Sparkles className="h-4 w-4 text-brand-primary" aria-hidden="true" />
                Featured Recipes
              </h2>
              <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
                {featured.map((recipe, index) => (
                  <RecipeCard
                    key={`featured-${recipe.id}`}
                    recipe={recipe}
                    featured
                    badgeLabel={index === 0 ? 'Top Rated' : 'Most Popular'}
                    instantiating={instantiatingId === recipe.id}
                    onOpen={(id) => void openDetail(id)}
                    onInstantiate={(id) => void handleQuickInstantiate(id)}
                  />
                ))}
              </div>
            </section>
          )}
          {/* Featured recipes live in the promoted row above - never repeated here. */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4" data-testid="recipe-grid">
            {items
              .filter((recipe) => !featured.some((pick) => pick.id === recipe.id))
              .map((recipe) => (
              <RecipeCard
                key={recipe.id}
                recipe={recipe}
                instantiating={instantiatingId === recipe.id}
                onOpen={(id) => void openDetail(id)}
                onInstantiate={(id) => void handleQuickInstantiate(id)}
              />
            ))}
          </div>
          {total > PAGE_SIZE && (
            <div className="flex items-center justify-between">
              <span className="text-xs text-slate-500 dark:text-slate-400">
                {offset + 1}-{Math.min(offset + PAGE_SIZE, total)} of {total}
              </span>
              <div className="flex items-center gap-2">
                <Button variant="outline" size="sm" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
                  <ChevronLeft className="h-4 w-4" /> Prev
                </Button>
                <span className="text-xs text-slate-500 dark:text-slate-400">Page {Math.floor(offset / PAGE_SIZE) + 1} / {pageCount}</span>
                <Button variant="outline" size="sm" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>
                  Next <ChevronRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          )}
        </>
      )}

      {/* Detail drawer */}
      {detail && (
        <div className="fixed inset-0 z-40" role="dialog" aria-label={`Recipe details: ${detail.title}`}>
          <div className="absolute inset-0 bg-slate-900/40" onClick={closeDetail} data-testid="drawer-backdrop" />
          <aside className="absolute right-0 top-0 h-full w-full max-w-md bg-white dark:bg-slate-900 shadow-xl overflow-y-auto p-5 space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="text-lg font-bold text-slate-900 dark:text-slate-50">{detail.title}</h2>
                <p className="text-xs text-slate-500 dark:text-slate-400 font-mono">{detail.slug} · v{detail.version}</p>
              </div>
              <button type="button" onClick={closeDetail} aria-label="Close details" className="p-1 rounded hover:bg-slate-100 dark:hover:bg-slate-800">
                <X className="h-5 w-5 text-slate-500 dark:text-slate-400" />
              </button>
            </div>

            <p className="text-sm text-slate-600 dark:text-slate-300 whitespace-pre-line">
              {detail.description || 'No description provided.'}
            </p>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <VisibilityBadge visibility={detail.visibility} />
              <Badge variant={detail.moderation_status === 'approved' ? 'success' : detail.moderation_status === 'pending' ? 'warning' : 'danger'}>
                {detail.moderation_status}
              </Badge>
              <CategoryBadge category={detail.category} />
              {(detail.tags || []).map((tag) => (
                <span key={tag} className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-700 text-slate-500 dark:text-slate-300">#{tag}</span>
              ))}
            </div>

            <div className="rounded-lg border border-slate-200 dark:border-slate-700 p-3 space-y-2">
              <p className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wide">Community rating</p>
              <div className="flex items-center gap-3">
                <Stars value={(detail.my_rating ?? Number(detail.rating_avg)) || 0} onSelect={(value) => void handleRate(value)} />
                <span className="text-xs text-slate-500 dark:text-slate-400">
                  {detail.rating_count > 0
                    ? `${Number(detail.rating_avg).toFixed(1)} average · ${detail.rating_count} vote${detail.rating_count === 1 ? '' : 's'}`
                    : 'No votes yet - be the first'}
                </span>
              </div>
              {detail.my_rating !== null && (
                <Button variant="ghost" size="sm" onClick={() => void handleWithdraw()}>Withdraw my vote</Button>
              )}
            </div>

            {lineage.length > 1 && (
              <div className="space-y-1">
                <p className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wide">Version lineage</p>
                <ul className="space-y-1">
                  {lineage.map((entry) => (
                    <li key={entry.id} className="flex items-center justify-between text-xs text-slate-600 dark:text-slate-300">
                      <span className="font-mono">{entry.slug}</span>
                      <Badge variant={entry.relation === 'current' ? 'success' : 'neutral'}>{entry.relation}</Badge>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {canModerate && detail.moderation_status === 'pending' && (
              <div className="rounded-lg border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-900/20 p-3 space-y-2">
                <p className="text-xs font-semibold text-amber-700 dark:text-amber-300 flex items-center gap-1">
                  <ShieldCheck className="h-4 w-4" /> Awaiting moderation
                </p>
                <div className="flex gap-2">
                  <Button size="sm" onClick={() => void handleModerate(detail.id, 'approve')}>Approve</Button>
                  <Button variant="danger" size="sm" onClick={() => void handleModerate(detail.id, 'reject')}>Reject</Button>
                </div>
              </div>
            )}

            <Button
              className="w-full"
              isLoading={instantiating}
              disabled={detail.moderation_status !== 'approved'}
              onClick={() => void handleInstantiate()}
              data-testid="instantiate-button"
            >
              <Sparkles className="h-4 w-4 mr-1" />
              {detail.moderation_status === 'approved' ? 'Instantiate into architect session' : 'Available after approval'}
            </Button>
            {!currentProjectId && detail.moderation_status === 'approved' && (
              <p className="text-xs text-slate-500 dark:text-slate-400">No active project selected - pick one to instantiate.</p>
            )}
          </aside>
        </div>
      )}

      {detailLoading && !detail && (
        <div className="fixed bottom-4 right-4 z-50">
          <Skeleton className="h-10 w-48 rounded-lg" />
        </div>
      )}

      {/* Submit modal */}
      <Modal isOpen={submitOpen} onClose={() => setSubmitOpen(false)} title="Submit a recipe" subtitle="Submissions enter the moderation queue before appearing in the gallery.">
        <form onSubmit={handleSubmit} className="space-y-4">
          <Input
            id="recipe-title"
            label="Title"
            value={draft.title}
            onChange={(event) => setDraft({ ...draft, title: event.target.value })}
            placeholder="e.g. Containerized web app on Fargate"
          />
          <Textarea
            id="recipe-description"
            label="Description"
            rows={4}
            value={draft.description}
            onChange={(event) => setDraft({ ...draft, description: event.target.value })}
            placeholder="What does this recipe deploy? Which trade-offs does it encode?"
          />
          <div className="grid grid-cols-2 gap-3">
            <Input
              id="recipe-category-input"
              label="Category"
              value={draft.category}
              onChange={(event) => setDraft({ ...draft, category: event.target.value })}
              placeholder="e.g. compute"
            />
            <Select
              id="recipe-visibility"
              label="Visibility"
              value={draft.visibility}
              onChange={(event) => setDraft({ ...draft, visibility: event.target.value as RecipeVisibility })}
            >
              <option value="private">Private (just me)</option>
              <option value="org">Organization</option>
              <option value="public">Public (after review)</option>
            </Select>
          </div>
          <Input
            id="recipe-tags"
            label="Tags (comma separated)"
            value={draft.tags}
            onChange={(event) => setDraft({ ...draft, tags: event.target.value })}
            placeholder="e.g. ecs, graviton, cheap"
          />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setSubmitOpen(false)}>Cancel</Button>
            <Button type="submit" isLoading={submitBusy}>Submit for review</Button>
          </div>
        </form>
      </Modal>
    </div>
  );
};

export default RecipeGalleryPage;
