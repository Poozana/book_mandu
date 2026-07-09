"""
Simple collaborative + content-based recommendation system using Django ORM.
No external ML libraries needed.
"""
from django.db.models import Count, Q, Avg
from .models import Book, BookView, OrderItem, Review


def get_recommendations(user, limit=6):
    """
    Hybrid recommendation:
    1. Find books the user has bought or viewed
    2. Find other users who bought/viewed the same books
    3. Recommend books those users also bought/viewed (collaborative)
    4. Also recommend books in same categories (content-based)
    """
    recommended_ids = set()

    # Books user already interacted with
    viewed_book_ids = set(BookView.objects.filter(user=user).values_list('book_id', flat=True))
    purchased_book_ids = set(OrderItem.objects.filter(
        order__user=user).values_list('book_id', flat=True))
    interacted_ids = viewed_book_ids | purchased_book_ids

    # --- Collaborative Filtering ---
    if interacted_ids:
        # Users who also bought/viewed same books
        similar_users = OrderItem.objects.filter(
            book_id__in=interacted_ids
        ).exclude(order__user=user).values_list('order__user_id', flat=True).distinct()[:50]

        # Books those similar users bought
        collab_books = OrderItem.objects.filter(
            order__user_id__in=similar_users
        ).exclude(book_id__in=interacted_ids).values('book_id').annotate(
            score=Count('id')
        ).order_by('-score')[:limit]

        for item in collab_books:
            recommended_ids.add(item['book_id'])

    # --- Content-Based Filtering ---
    if interacted_ids and len(recommended_ids) < limit:
        # Get categories of books user interacted with
        from .models import Book as BookModel
        user_cats = BookModel.objects.filter(
            id__in=interacted_ids
        ).values_list('category_id', flat=True).distinct()

        content_books = BookModel.objects.filter(
            category_id__in=user_cats, stock__gt=0
        ).exclude(id__in=interacted_ids).exclude(
            id__in=recommended_ids
        ).order_by('-sales_count')[:limit]

        for b in content_books:
            recommended_ids.add(b.id)

    # --- Fallback: top rated books ---
    if len(recommended_ids) < limit:
        fallback = Book.objects.filter(stock__gt=0).exclude(
            id__in=interacted_ids | recommended_ids
        ).annotate(avg_r=Avg('reviews__rating')).order_by('-avg_r', '-sales_count')[:limit]
        for b in fallback:
            recommended_ids.add(b.id)

    if not recommended_ids:
        return Book.objects.filter(stock__gt=0).order_by('-sales_count')[:limit]

    books = Book.objects.filter(id__in=recommended_ids, stock__gt=0)[:limit]
    return books


def get_trending_books(limit=6, days=30):
    """Books trending based on recent sales velocity"""
    from django.utils import timezone
    from datetime import timedelta
    from django.db.models import Sum

    cutoff = timezone.now() - timedelta(days=days)
    trending_ids = OrderItem.objects.filter(
        order__created_at__gte=cutoff
    ).values('book_id').annotate(
        recent_sales=Sum('quantity')
    ).order_by('-recent_sales').values_list('book_id', flat=True)[:limit]

    if trending_ids:
        # Preserve order
        books = list(Book.objects.filter(id__in=trending_ids, stock__gt=0))
        id_order = list(trending_ids)
        books.sort(key=lambda b: id_order.index(b.id) if b.id in id_order else 999)
        if len(books) < limit:
            more = Book.objects.exclude(id__in=[b.id for b in books]).filter(
                stock__gt=0).order_by('-sales_count')[:limit - len(books)]
            books.extend(more)
        return books[:limit]

    return list(Book.objects.filter(stock__gt=0).order_by('-sales_count')[:limit])