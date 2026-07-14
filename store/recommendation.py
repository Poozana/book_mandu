"""
Improved hybrid recommendation system for PageTurn Books.

Upgrades over the original version:
  1. Uses ALL available signals (purchases, wishlist, reviews, views) instead
     of just purchases + views, and weights them by strength of intent.
  2. Recency-weighted views: a book viewed yesterday matters more than one
     viewed 3 months ago.
  3. Negative signal handling: a 1-2 star review dampens that book/category
     instead of being ignored.
  4. Item-based collaborative filtering ("bought together") instead of
     user-based. This is a single-pass query over orders that contain a
     book the user cares about, rather than first hunting for "similar
     users" and then their purchases -- fewer queries, and it degrades
     gracefully for stores with few users.
  5. Content-based scoring now considers BOTH category and author, weighted
     by how much the user liked the seed book, and blended with average
     rating so we don't just recommend whatever sells the most.
  6. Diversity cap so recommendations aren't all from one category.
  7. Optional `with_reasons=True` returns a "Because you liked X" style
     explanation per book, useful for the UI.
  8. Excludes items already in the user's cart, not just purchased/wishlisted.
  9. TF-IDF + cosine similarity (scikit-learn) over title/author/category/
     description gives a genuine content-based signal -- catches books that
     are thematically alike even across categories/authors, not just exact
     category or author matches. The similarity matrix is cached (6h TTL)
     since fitting TF-IDF over the whole catalog per-request would be slow.

Requires: scikit-learn (add to requirements.txt).
"""
from collections import defaultdict
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Avg, Count
from django.utils import timezone

from .models import Book, BookView, OrderItem, Review, UserProfile

# ── Tunable weights ─────────────────────────────────────────────────────────
WEIGHT_PURCHASE = 5
WEIGHT_WISHLIST = 3
WEIGHT_REVIEW_POSITIVE = 2      # rating >= 4
WEIGHT_REVIEW_NEGATIVE = -2     # rating <= 2
WEIGHT_VIEW_RECENT = 2          # viewed within RECENT_VIEW_DAYS
WEIGHT_VIEW_OLD = 1
WEIGHT_TFIDF = 4                # multiplier applied to text-similarity scores

RECENT_VIEW_DAYS = 14
MAX_PER_CATEGORY = 3            # diversity cap in the final list

TFIDF_CACHE_KEY = 'book_tfidf_similarity_v1'
TFIDF_CACHE_TIMEOUT = 60 * 60 * 6  # 6 hours -- descriptions rarely change


# ── TF-IDF / cosine similarity content model ────────────────────────────────

def _build_tfidf_matrix():
    """
    Fit a TF-IDF vectorizer over every in-catalog book's text (title, author,
    category, description -- description weighted higher) and return the
    pairwise cosine similarity matrix plus the book_id order it corresponds
    to. This is the expensive part (O(n) text processing + O(n^2) similarity),
    so it's cached rather than recomputed per request.
    """
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    books = list(Book.objects.select_related('category').values(
        'id', 'title', 'author', 'category__name', 'description'
    ))
    if len(books) < 2:
        return None, []

    book_ids = [b['id'] for b in books]
    corpus = [
        f"{b['title']} {b['author']} {b['category__name'] or ''} "
        f"{b['description']} {b['description']}"  # description weighted x2
        for b in books
    ]

    vectorizer = TfidfVectorizer(stop_words='english', max_features=8000, min_df=1)
    tfidf_matrix = vectorizer.fit_transform(corpus)
    similarity = cosine_similarity(tfidf_matrix)
    return similarity, book_ids


def _get_tfidf_similarity():
    """Cached accessor -- returns (similarity_matrix, book_ids) or (None, [])."""
    cached = cache.get(TFIDF_CACHE_KEY)
    if cached is not None:
        return cached
    result = _build_tfidf_matrix()
    cache.set(TFIDF_CACHE_KEY, result, TFIDF_CACHE_TIMEOUT)
    return result


def invalidate_tfidf_cache():
    """Call this from a post_save/post_delete signal on Book so edits to a
    title/description/category are reflected without waiting for the TTL."""
    cache.delete(TFIDF_CACHE_KEY)


def get_content_similar_books(book, limit=4, exclude_ids=None):
    """
    True content-based filtering: TF-IDF over book text + cosine similarity,
    rather than exact category/author matching. Returns [(Book, score), ...]
    sorted by similarity, highest first.
    """
    similarity, book_ids = _get_tfidf_similarity()
    if similarity is None or book.id not in book_ids:
        return []

    exclude_ids = exclude_ids or set()
    idx = book_ids.index(book.id)
    scored = [
        (book_ids[j], similarity[idx][j])
        for j in range(len(book_ids))
        if book_ids[j] != book.id and book_ids[j] not in exclude_ids and similarity[idx][j] > 0
    ]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    top = scored[:limit]

    books_by_id = Book.objects.filter(id__in=[bid for bid, _ in top], stock__gt=0).in_bulk()
    return [(books_by_id[bid], score) for bid, score in top if bid in books_by_id]


def _get_user_signals(user):
    """
    Build {book_id: weight} for everything we know the user cares about
    (positive or negative), plus the set of book_ids to exclude from the
    final recommendations (things they already own/wishlisted/viewed).
    """
    signals = defaultdict(float)
    exclude_ids = set()

    purchased_ids = OrderItem.objects.filter(
        order__user=user, book_id__isnull=False
    ).values_list('book_id', flat=True)
    for bid in purchased_ids:
        signals[bid] += WEIGHT_PURCHASE
        exclude_ids.add(bid)

    try:
        wishlist_ids = user.profile.wishlist.values_list('id', flat=True)
        for bid in wishlist_ids:
            signals[bid] += WEIGHT_WISHLIST
            exclude_ids.add(bid)
    except UserProfile.DoesNotExist:
        pass

    for bid, rating in Review.objects.filter(user=user).values_list('book_id', 'rating'):
        if rating >= 4:
            signals[bid] += WEIGHT_REVIEW_POSITIVE
        elif rating <= 2:
            signals[bid] += WEIGHT_REVIEW_NEGATIVE

    cutoff = timezone.now() - timedelta(days=RECENT_VIEW_DAYS)
    for bid, viewed_at in BookView.objects.filter(user=user).values_list('book_id', 'viewed_at'):
        signals[bid] += WEIGHT_VIEW_RECENT if viewed_at >= cutoff else WEIGHT_VIEW_OLD
        exclude_ids.add(bid)

    # Don't recommend what's already sitting in the cart
    if hasattr(user, 'cart'):
        exclude_ids.update(user.cart.items.values_list('book_id', flat=True))

    return signals, exclude_ids


def _item_based_scores(seed_ids, exclude_ids):
    """
    'Customers who bought a seed book also bought...' -- single query over
    every order that contains a seed book, counting co-occurring books.
    """
    if not seed_ids:
        return {}

    order_ids = OrderItem.objects.filter(
        book_id__in=seed_ids
    ).values_list('order_id', flat=True).distinct()

    co_purchases = (
        OrderItem.objects.filter(order_id__in=order_ids)
        .exclude(book_id__in=exclude_ids)
        .exclude(book_id__isnull=True)
        .values('book_id')
        .annotate(freq=Count('id'))
    )
    return {row['book_id']: row['freq'] for row in co_purchases}


def _content_based_scores(signals, exclude_ids):
    """
    Score candidate books by shared category/author with whatever the user
    has a *positive* signal on, weighted by that signal's strength and
    blended with the candidate's own average rating.
    """
    seed_book_ids = [bid for bid, w in signals.items() if w > 0]
    if not seed_book_ids:
        return {}

    seed_books = Book.objects.filter(id__in=seed_book_ids)
    category_weight = defaultdict(float)
    author_weight = defaultdict(float)
    for b in seed_books:
        w = signals[b.id]
        if b.category_id:
            category_weight[b.category_id] += w
        author_weight[b.author] += w

    candidates = Book.objects.filter(stock__gt=0).exclude(id__in=exclude_ids).exclude(
        id__in=seed_book_ids
    ).filter(
        Q_category_or_author(category_weight.keys(), author_weight.keys())
    ).annotate(avg_rating=Avg('reviews__rating'))

    scores = {}
    for b in candidates:
        score = category_weight.get(b.category_id, 0) + author_weight.get(b.author, 0)
        score += (b.avg_rating or 0) * 0.5   # small nudge toward well-reviewed books
        scores[b.id] = score
    return scores


def Q_category_or_author(category_ids, authors):
    from django.db.models import Q
    category_ids = list(category_ids)
    authors = list(authors)
    q = Q()
    if category_ids:
        q |= Q(category_id__in=category_ids)
    if authors:
        q |= Q(author__in=authors)
    return q


def _apply_diversity_cap(ranked_ids, limit):
    """Walk the ranked list and cap how many results come from one category."""
    books_by_id = Book.objects.filter(id__in=ranked_ids).select_related('category').in_bulk()
    category_counts = defaultdict(int)
    final_ids = []
    for bid in ranked_ids:
        book = books_by_id.get(bid)
        if not book:
            continue
        cat_id = book.category_id
        if category_counts[cat_id] >= MAX_PER_CATEGORY:
            continue
        final_ids.append(bid)
        category_counts[cat_id] += 1
        if len(final_ids) >= limit:
            break
    return final_ids


def get_recommendations(user, limit=6, with_reasons=False):
    """
    Hybrid recommendation combining item-based collaborative filtering and
    content-based (category/author) scoring into one blended ranking, with
    a diversity cap and a top-rated fallback for cold-start users.

    Returns a list of Book objects (default), or a list of
    (Book, reason_string) tuples if with_reasons=True.
    """
    signals, exclude_ids = _get_user_signals(user)
    seed_ids = [bid for bid, w in signals.items() if w > 0]

    combined = defaultdict(float)
    reasons = {}

    collab_scores = _item_based_scores(seed_ids, exclude_ids)
    for bid, score in collab_scores.items():
        combined[bid] += score * 1.5   # collaborative signal weighted higher
        reasons.setdefault(bid, "Customers who bought similar books also liked this")

    content_scores = _content_based_scores(signals, exclude_ids)
    for bid, score in content_scores.items():
        combined[bid] += score
        reasons.setdefault(bid, "Because of books you've read or liked")

    # TF-IDF / cosine similarity: for each book the user has a positive
    # signal on, pull its nearest neighbors by text similarity and weight
    # each neighbor by (user's signal strength for the seed) x (similarity).
    seed_books = Book.objects.filter(id__in=seed_ids) if seed_ids else Book.objects.none()
    for seed_book in seed_books:
        for similar_book, sim_score in get_content_similar_books(
            seed_book, limit=5, exclude_ids=exclude_ids
        ):
            combined[similar_book.id] += signals[seed_book.id] * sim_score * WEIGHT_TFIDF
            reasons[similar_book.id] = f'Because you liked "{seed_book.title}"'

    # Fallback for users with no/weak signal: top-rated in-stock books
    if len(combined) < limit:
        fallback = Book.objects.filter(stock__gt=0).exclude(
            id__in=set(exclude_ids) | set(combined.keys())
        ).annotate(avg_r=Avg('reviews__rating')).order_by('-avg_r', '-sales_count')[:limit * 2]
        for b in fallback:
            combined.setdefault(b.id, 0.01)
            reasons.setdefault(b.id, "Highly rated by other readers")

    ranked_ids = [bid for bid, _ in sorted(combined.items(), key=lambda kv: kv[1], reverse=True)]
    final_ids = _apply_diversity_cap(ranked_ids, limit)

    if not final_ids:
        top = list(Book.objects.filter(stock__gt=0).order_by('-sales_count')[:limit])
        return [(b, "Popular right now") for b in top] if with_reasons else top

    books_by_id = Book.objects.filter(id__in=final_ids, stock__gt=0).in_bulk()
    ordered_books = [books_by_id[bid] for bid in final_ids if bid in books_by_id]

    if with_reasons:
        return [(b, reasons.get(b.id, "Recommended for you")) for b in ordered_books]
    return ordered_books


def get_similar_books(book, limit=4):
    """
    Better 'related books' for the book detail page. Primary signal is
    TF-IDF text similarity (catches thematically similar books even across
    categories); falls back to category/author matching, ranked by rating
    and sales, to fill any remaining slots -- covers new books or ones with
    thin descriptions where TF-IDF has little to work with.
    Drop-in replacement for the plain category filter in book_detail().
    """
    from django.db.models import Q

    results = [b for b, _ in get_content_similar_books(book, limit=limit)]
    if len(results) >= limit:
        return results

    have_ids = {b.id for b in results} | {book.pk}
    fallback = Book.objects.filter(
        Q(category=book.category) | Q(author=book.author)
    ).exclude(id__in=have_ids).filter(stock__gt=0).annotate(
        avg_rating=Avg('reviews__rating')
    ).order_by('-avg_rating', '-sales_count')[:limit - len(results)]

    return results + list(fallback)


def get_trending_books(limit=6, days=30):
    """Books trending based on recent sales velocity (unchanged logic)."""
    from django.db.models import Sum

    cutoff = timezone.now() - timedelta(days=days)
    trending_ids = OrderItem.objects.filter(
        order__created_at__gte=cutoff
    ).values('book_id').annotate(
        recent_sales=Sum('quantity')
    ).order_by('-recent_sales').values_list('book_id', flat=True)[:limit]

    if trending_ids:
        books = list(Book.objects.filter(id__in=trending_ids, stock__gt=0))
        id_order = list(trending_ids)
        books.sort(key=lambda b: id_order.index(b.id) if b.id in id_order else 999)
        if len(books) < limit:
            more = Book.objects.exclude(id__in=[b.id for b in books]).filter(
                stock__gt=0).order_by('-sales_count')[:limit - len(books)]
            books.extend(more)
        return books[:limit]

    return list(Book.objects.filter(stock__gt=0).order_by('-sales_count')[:limit])