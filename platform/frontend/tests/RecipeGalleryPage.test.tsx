// SPDX-License-Identifier: MPL-2.0
/**
 * P5.6 — Recipe Gallery page behaviour.
 *
 * The service layer is a hoisted double (no fetch, no network), so every
 * assertion is about OBSERVABLE behaviour:
 *
 *   1. the gallery renders cards from the SERVER page (filters reach the
 *      server as query params — never narrowed client-side);
 *   2. clicking a card opens the detail drawer with lineage + rating;
 *   3. the INSTANTIATE CTA rides the architect-session path with the ACTIVE
 *      project id;
 *   4. the submit modal posts a parsed payload and lands on "My Recipes";
 *   5. the Moderation tab and approve/reject controls appear ONLY when the
 *      abilities answer permits them;
 *   6. a failed load renders an ERROR panel, never an empty gallery.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import RecipeGalleryPage from '../pages/RecipeGalleryPage';

const recipes = vi.hoisted(() => ({
  listRecipes: vi.fn(),
  listCategories: vi.fn(),
  listPending: vi.fn(),
  getRecipe: vi.fn(),
  submitRecipe: vi.fn(),
  moderateRecipe: vi.fn(),
  createVersion: vi.fn(),
  listVersions: vi.fn(),
  rateRecipe: vi.fn(),
  withdrawRate: vi.fn(),
  instantiateRecipe: vi.fn(),
}));

const abilities = vi.hoisted(() => ({ can: vi.fn((_action: string): boolean => false) }));

vi.mock('../services/recipeService', () => ({
  __esModule: true,
  recipeService: {
    listRecipes: (...args: unknown[]) => recipes.listRecipes(...args),
    listCategories: (...args: unknown[]) => recipes.listCategories(...args),
    listPending: (...args: unknown[]) => recipes.listPending(...args),
    getRecipe: (...args: unknown[]) => recipes.getRecipe(...args),
    submitRecipe: (...args: unknown[]) => recipes.submitRecipe(...args),
    moderateRecipe: (...args: unknown[]) => recipes.moderateRecipe(...args),
    createVersion: (...args: unknown[]) => recipes.createVersion(...args),
    listVersions: (...args: unknown[]) => recipes.listVersions(...args),
    rateRecipe: (...args: unknown[]) => recipes.rateRecipe(...args),
    withdrawRate: (...args: unknown[]) => recipes.withdrawRate(...args),
    instantiateRecipe: (...args: unknown[]) => recipes.instantiateRecipe(...args),
  },
}));

vi.mock('../hooks/useAbilities', () => ({
  __esModule: true,
  useAbilities: () => ({ can: (action: string) => abilities.can(action) }),
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const PROJECT_STATE = { currentProjectId: 'proj-alpha', currentProject: { id: 'proj-alpha' } };

vi.mock('../store/useProjectStore', () => {
  const useProjectStore = Object.assign(
    (selector: (state: typeof PROJECT_STATE) => unknown) => selector(PROJECT_STATE),
    { getState: () => PROJECT_STATE },
  );
  return { __esModule: true, useProjectStore };
});

const RECIPE = {
  id: 'rec-1',
  slug: 'containerized-web-app',
  title: 'Containerized Web App',
  description: 'Fargate + ALB + RDS starter.',
  intent_class: 'web_app',
  category: 'compute',
  tags: ['ecs', 'graviton'],
  visibility: 'public' as const,
  moderation_status: 'approved' as const,
  submitted_by: 'uid-alice',
  version: 1,
  parent_recipe_id: null,
  rating_avg: 4,
  rating_count: 2,
  is_active: true,
  created_at: '2026-12-01T00:00:00',
};

const PENDING_RECIPE = { ...RECIPE, id: 'rec-2', slug: 'pending-one', title: 'Pending One', moderation_status: 'pending' as const };

function renderPage() {
  return render(
    <MemoryRouter>
      <RecipeGalleryPage />
    </MemoryRouter>,
  );
}

describe('RecipeGalleryPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    abilities.can.mockReturnValue(false);
    recipes.listRecipes.mockResolvedValue({ items: [RECIPE], total: 1, limit: 12, offset: 0, count: 1 });
    recipes.listCategories.mockResolvedValue({ categories: ['compute'] });
    recipes.listPending.mockResolvedValue({ items: [], total: 0, limit: 12, offset: 0, count: 0 });
    recipes.getRecipe.mockResolvedValue({ ...RECIPE, my_rating: null, param_schema: {}, variants: [] });
    recipes.listVersions.mockResolvedValue({ recipe_id: 'rec-1', versions: [{ ...RECIPE, relation: 'current' }], count: 1 });
    recipes.submitRecipe.mockResolvedValue({ recipe: { ...RECIPE, id: 'rec-3' }, message: 'pending moderation' });
    recipes.moderateRecipe.mockResolvedValue({ recipe: RECIPE });
    recipes.rateRecipe.mockResolvedValue({ recipe_id: 'rec-1', your_rating: 5, rating_avg: 4.2, rating_count: 3 });
    recipes.withdrawRate.mockResolvedValue({ recipe_id: 'rec-1', removed: true, rating_avg: 4, rating_count: 1 });
    recipes.instantiateRecipe.mockResolvedValue({ session_id: 'sess-9', status: 'proposed', recipe_id: 'rec-1', recipe_slug: 'containerized-web-app' });
  });

  it('renders gallery cards from the server page', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId(`recipe-card-${RECIPE.id}`)).toBeTruthy());
    expect(screen.getByText('Containerized Web App')).toBeTruthy();
    expect(screen.getByText(/4\.0 \(2\)|4 \(2\)/)).toBeTruthy();
    expect(recipes.listRecipes).toHaveBeenCalled();
  });

  it('sends the search term to the SERVER as a query param', async () => {
    const user = userEvent.setup();
    renderPage();
    await waitFor(() => expect(recipes.listRecipes).toHaveBeenCalled());
    await user.type(screen.getByLabelText(/search/i), 'fargate');
    await user.click(screen.getByRole('button', { name: /^search$/i }));
    await waitFor(() =>
      expect(recipes.listRecipes).toHaveBeenCalledWith(
        expect.objectContaining({ q: 'fargate' }),
      ),
    );
  });

  it('opening a card loads detail + lineage into the drawer', async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId(`recipe-card-${RECIPE.id}`));
    await waitFor(() => expect(recipes.getRecipe).toHaveBeenCalledWith(RECIPE.id));
    const drawer = await screen.findByRole('dialog');
    expect(within(drawer).getByText('Fargate + ALB + RDS starter.')).toBeTruthy();
    expect(recipes.listVersions).toHaveBeenCalledWith(RECIPE.id);
  });

  it('INSTANTIATE rides the architect path with the active project', async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId(`recipe-card-${RECIPE.id}`));
    const cta = await screen.findByTestId('instantiate-button');
    await user.click(cta);
    await waitFor(() =>
      expect(recipes.instantiateRecipe).toHaveBeenCalledWith(RECIPE.id, 'proj-alpha'),
    );
  });

  it('submit modal posts a parsed payload', async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole('button', { name: /submit recipe/i }));
    await user.type(screen.getByLabelText(/^title$/i), 'My Custom Stack');
    await user.type(screen.getByLabelText(/description/i), 'Something opinionated.');
    await user.type(screen.getByLabelText(/tags/i), 'ecs , graviton,,');
    await user.click(screen.getByRole('button', { name: /submit for review/i }));
    await waitFor(() =>
      expect(recipes.submitRecipe).toHaveBeenCalledWith(
        expect.objectContaining({
          title: 'My Custom Stack',
          description: 'Something opinionated.',
          tags: ['ecs', 'graviton'],
          visibility: 'private',
        }),
      ),
    );
    // Lands on the author's own desk afterwards.
    await waitFor(() =>
      expect(recipes.listRecipes).toHaveBeenLastCalledWith(
        expect.objectContaining({ mine: true }),
      ),
    );
  });

  it('hides the moderation tab without the ability, shows it with it', async () => {
    const { unmount } = renderPage();
    await waitFor(() => expect(screen.queryByTestId('tab-moderation')).toBeNull());
    unmount();

    abilities.can.mockImplementation((action: string) => action === 'recipe:moderate');
    const user = userEvent.setup();
    renderPage();
    const tab = await screen.findByTestId('tab-moderation');
    // The queue loads lazily WHEN the moderator opens the desk.
    await user.click(tab);
    await waitFor(() => expect(recipes.listPending).toHaveBeenCalled());
  });

  it('offers approve/reject for a pending recipe when moderator', async () => {
    abilities.can.mockImplementation((action: string) => action === 'recipe:moderate');
    recipes.listPending.mockResolvedValue({ items: [PENDING_RECIPE], total: 1, limit: 12, offset: 0, count: 1 });
    recipes.getRecipe.mockResolvedValue({ ...PENDING_RECIPE, my_rating: null, param_schema: {}, variants: [] });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId('tab-moderation'));
    await user.click(await screen.findByTestId(`recipe-card-${PENDING_RECIPE.id}`));
    const approve = await screen.findByRole('button', { name: /^approve$/i });
    await user.click(approve);
    await waitFor(() =>
      expect(recipes.moderateRecipe).toHaveBeenCalledWith(PENDING_RECIPE.id, 'approve'),
    );
  });

  it('star clicks cast a rating', async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId(`recipe-card-${RECIPE.id}`));
    const drawer = await screen.findByRole('dialog');
    expect(within(drawer).getByText('Fargate + ALB + RDS starter.')).toBeTruthy();
    const fiveStar = within(drawer).getByLabelText(/rate 5 stars/i);
    await user.click(fiveStar);
    await waitFor(() => expect(recipes.rateRecipe).toHaveBeenCalledWith(RECIPE.id, 5));
  });

  it('a failed load renders an error panel, not an empty gallery', async () => {
    recipes.listRecipes.mockRejectedValue(new Error('backend exploded'));
    renderPage();
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    expect(screen.getByText(/could not load recipes/i)).toBeTruthy();
  });

  describe('Recipe card chrome (UX-R10)', () => {
    it('lifts the card via the interactive Card variant, click target unchanged', async () => {
      renderPage();
      const shell = await screen.findByTestId(`recipe-card-shell-${RECIPE.id}`);
      expect(shell.className).toContain('hover:-translate-y-0.5');
      expect(shell.className).toContain('cursor-pointer');
      expect(screen.getByTestId(`recipe-card-${RECIPE.id}`)).toBeTruthy();
    });

    it('shows the provider chip for submitted_by', async () => {
      renderPage();
      expect(await screen.findByTestId(`recipe-provider-chip-${RECIPE.id}`)).toHaveTextContent(
        'by uid-alice',
      );
    });

    it('omits the provider chip when submitted_by is null', async () => {
      recipes.listRecipes.mockResolvedValue({
        items: [{ ...RECIPE, id: 'rec-anon', submitted_by: null }],
        total: 1, limit: 12, offset: 0, count: 1,
      });
      renderPage();
      await screen.findByTestId('recipe-card-rec-anon');
      expect(screen.queryByText(/^by /i)).toBeNull();
    });

    it('renders tags as bordered chip pills with dark counterparts', async () => {
      renderPage();
      const tag = await screen.findByText('#ecs');
      expect(tag.className).toContain('rounded-full');
      expect(tag.className).toContain('dark:bg-slate-700/50');
    });
  });

  describe('Recipe category chips (UX-R10)', () => {
    it('narrows through the chips using the existing server category param', async () => {
      const user = userEvent.setup();
      renderPage();
      const computeChip = await screen.findByRole('button', { name: 'compute' });
      await user.click(computeChip);
      await waitFor(() =>
        expect(recipes.listRecipes).toHaveBeenLastCalledWith(
          expect.objectContaining({ category: 'compute' }),
        ),
      );
      expect(computeChip).toHaveAttribute('aria-pressed', 'true');

      await user.click(screen.getByTestId('recipe-category-chip-all'));
      await waitFor(() =>
        expect(recipes.listRecipes).toHaveBeenLastCalledWith(
          expect.objectContaining({ category: undefined }),
        ),
      );
    });

    it('keeps the chips away from the moderation tab', async () => {
      abilities.can.mockImplementation((action: string) => action === 'recipe:moderate');
      const user = userEvent.setup();
      renderPage();
      await user.click(await screen.findByTestId('tab-moderation'));
      await waitFor(() => expect(screen.queryByTestId('recipe-category-chips')).toBeNull());
    });
  });
});
