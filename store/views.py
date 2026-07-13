from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.contrib import messages
from django.db.models import Q, Avg, Count, Sum, F
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.core.paginator import Paginator
from datetime import timedelta
import json

from .models import (Book, Category, Review, Cart, CartItem, Order, OrderItem,
                     UserProfile, SearchHistory, BookView)
from .recommendation import get_recommendations, get_trending_books


# ─── Helpers ──────────────────────────────────────────────────────────────────

def is_admin(user):
    return user.is_authenticated and (user.is_staff or
           hasattr(user, 'profile') and user.profile.is_admin_user)


def get_or_create_profile(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


# ─── Auth Views ───────────────────────────────────────────────────────────────

def user_login(request):
    if request.user.is_authenticated:
        return redirect('home')
    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        user = authenticate(request, username=username, password=password)
        if user:
            if user.is_staff or (hasattr(user, 'profile') and user.profile.is_admin_user):
                messages.error(request, 'Admin users must use the admin login page.')
                return redirect('admin_login')
            login(request, user)
            next_url = request.GET.get('next', 'home')
            return redirect(next_url)
        messages.error(request, 'Invalid username or password.')
    return render(request, 'store/login.html')


def admin_login(request):
    if request.user.is_authenticated and is_admin(request.user):
        return redirect('admin_dashboard')
    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        user = authenticate(request, username=username, password=password)
        if user and (user.is_staff or (hasattr(user, 'profile') and user.profile.is_admin_user)):
            login(request, user)
            return redirect('admin_dashboard')
        messages.error(request, 'Invalid admin credentials.')
    return render(request, 'store/admin_login.html')


def user_logout(request):
    logout(request)
    return redirect('user_login')


def register(request):
    if request.user.is_authenticated:
        return redirect('home')
    if request.method == 'POST':
        username = request.POST.get('username')
        email = request.POST.get('email')
        password1 = request.POST.get('password1')
        password2 = request.POST.get('password2')
        first_name = request.POST.get('first_name', '')
        last_name = request.POST.get('last_name', '')

        if password1 != password2:
            messages.error(request, 'Passwords do not match.')
            return render(request, 'store/register.html')
        if User.objects.filter(username=username).exists():
            messages.error(request, 'Username already taken.')
            return render(request, 'store/register.html')
        if User.objects.filter(email=email).exists():
            messages.error(request, 'Email already registered.')
            return render(request, 'store/register.html')

        user = User.objects.create_user(
            username=username, email=email, password=password1,
            first_name=first_name, last_name=last_name
        )
        UserProfile.objects.create(user=user)
        login(request, user)
        messages.success(request, f'Welcome, {first_name or username}! Your account has been created.')
        return redirect('home')
    return render(request, 'store/register.html')


# ─── Public Views ─────────────────────────────────────────────────────────────

def home(request):
    featured_books = Book.objects.filter(is_featured=True, stock__gt=0)[:8]
    categories = Category.objects.annotate(book_count=Count('books')).filter(book_count__gt=0)
    trending = get_trending_books(limit=6)
    new_arrivals = Book.objects.filter(stock__gt=0).order_by('-created_at')[:6]
    top_rated = Book.objects.filter(stock__gt=0).annotate(
        avg_rating=Avg('reviews__rating'), review_cnt=Count('reviews')
    ).filter(review_cnt__gt=0).order_by('-avg_rating')[:6]

    recommendations = []
    if request.user.is_authenticated:
        recommendations = get_recommendations(request.user, limit=6)

    context = {
        'featured_books': featured_books,
        'categories': categories,
        'trending': trending,
        'new_arrivals': new_arrivals,
        'top_rated': top_rated,
        'recommendations': recommendations,
    }
    return render(request, 'store/home.html', context)


def book_list(request):
    books = Book.objects.filter(stock__gt=0)
    categories = Category.objects.all()
    category_slug = request.GET.get('category')
    sort_by = request.GET.get('sort', 'title')
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')
    min_rating = request.GET.get('min_rating')

    if category_slug:
        books = books.filter(category__slug=category_slug)

    if min_price:
        books = books.filter(price__gte=min_price)
    if max_price:
        books = books.filter(price__lte=max_price)

    if sort_by == 'price_asc':
        books = books.order_by('price')
    elif sort_by == 'price_desc':
        books = books.order_by('-price')
    elif sort_by == 'rating':
        books = books.annotate(avg_r=Avg('reviews__rating')).order_by('-avg_r')
    elif sort_by == 'bestseller':
        books = books.order_by('-sales_count')
    elif sort_by == 'newest':
        books = books.order_by('-created_at')
    else:
        books = books.order_by('title')

    if min_rating:
        books = books.annotate(avg_r=Avg('reviews__rating')).filter(avg_r__gte=float(min_rating))

    paginator = Paginator(books, 12)
    page = paginator.get_page(request.GET.get('page'))

    context = {
        'books': page,
        'categories': categories,
        'selected_category': category_slug,
        'sort_by': sort_by,
    }
    return render(request, 'store/book_list.html', context)


def book_detail(request, pk):
    book = get_object_or_404(Book, pk=pk)
    reviews = book.reviews.select_related('user').order_by('-created_at')
    user_review = None
    related_books = Book.objects.filter(
        category=book.category
    ).exclude(pk=pk).filter(stock__gt=0)[:4]

    if request.user.is_authenticated:
        user_review = reviews.filter(user=request.user).first()
        # Track view for recommendations
        BookView.objects.create(
            user=request.user, book=book,
            session_key=request.session.session_key or ''
        )
    else:
        session_key = request.session.session_key
        if session_key:
            BookView.objects.create(book=book, session_key=session_key)

    # Rating breakdown
    rating_breakdown = {}
    for i in range(5, 0, -1):
        count = reviews.filter(rating=i).count()
        rating_breakdown[i] = {
            'count': count,
            'percent': round(count / reviews.count() * 100) if reviews.count() > 0 else 0
        }

    context = {
        'book': book,
        'reviews': reviews,
        'user_review': user_review,
        'related_books': related_books,
        'rating_breakdown': rating_breakdown,
        'in_wishlist': request.user.is_authenticated and book in request.user.profile.wishlist.all() if hasattr(request.user, 'profile') else False,
    }
    return render(request, 'store/book_detail.html', context)


def search(request):
    query = request.GET.get('q', '').strip()
    books = Book.objects.none()

    if query:
        books = Book.objects.filter(
            Q(title__icontains=query) |
            Q(author__icontains=query) |
            Q(description__icontains=query) |
            Q(isbn__icontains=query) |
            Q(category__name__icontains=query)
        ).distinct()

        if request.user.is_authenticated:
            SearchHistory.objects.create(user=request.user, query=query, results_count=books.count())
        else:
            SearchHistory.objects.create(query=query, results_count=books.count())

    paginator = Paginator(books, 12)
    page = paginator.get_page(request.GET.get('page'))

    return render(request, 'store/search.html', {'books': page, 'query': query})


def search_suggestions(request):
    q = request.GET.get('q', '')
    if len(q) < 2:
        return JsonResponse({'suggestions': []})
    books = Book.objects.filter(
        Q(title__icontains=q) | Q(author__icontains=q)
    )[:8]
    data = [{'id': b.id, 'title': b.title, 'author': b.author, 'price': str(b.price)} for b in books]
    return JsonResponse({'suggestions': data})


# ─── Review Views ─────────────────────────────────────────────────────────────

@login_required
def add_review(request, pk):
    book = get_object_or_404(Book, pk=pk)
    if request.method == 'POST':
        rating = int(request.POST.get('rating', 5))
        title = request.POST.get('title', '')
        comment = request.POST.get('comment', '')
        Review.objects.update_or_create(
            book=book, user=request.user,
            defaults={'rating': rating, 'title': title, 'comment': comment}
        )
        messages.success(request, 'Your review has been submitted!')
    return redirect('book_detail', pk=pk)


@login_required
def delete_review(request, pk):
    review = get_object_or_404(Review, pk=pk, user=request.user)
    book_pk = review.book.pk
    review.delete()
    messages.success(request, 'Review deleted.')
    return redirect('book_detail', pk=book_pk)


# ─── Cart Views ───────────────────────────────────────────────────────────────

@login_required
def cart(request):
    cart_obj, _ = Cart.objects.get_or_create(user=request.user)
    return render(request, 'store/cart.html', {'cart': cart_obj})


@login_required
def add_to_cart(request, pk):
    book = get_object_or_404(Book, pk=pk)
    cart_obj, _ = Cart.objects.get_or_create(user=request.user)
    item, created = CartItem.objects.get_or_create(cart=cart_obj, book=book)
    if not created:
        if item.quantity < book.stock:
            item.quantity += 1
            item.save()
            messages.success(request, f'Added another copy of "{book.title}".')
        else:
            messages.warning(request, 'No more stock available.')
    else:
        messages.success(request, f'"{book.title}" added to cart.')
    return redirect(request.META.get('HTTP_REFERER', 'cart'))


@login_required
def remove_from_cart(request, item_id):
    item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    item.delete()
    messages.success(request, 'Item removed from cart.')
    return redirect('cart')


@login_required
def update_cart(request, item_id):
    item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    qty = int(request.POST.get('quantity', 1))
    if qty < 1:
        item.delete()
    elif qty <= item.book.stock:
        item.quantity = qty
        item.save()
    return redirect('cart')


# ─── Wishlist ─────────────────────────────────────────────────────────────────

@login_required
def toggle_wishlist(request, pk):
    book = get_object_or_404(Book, pk=pk)
    profile = get_or_create_profile(request.user)
    if book in profile.wishlist.all():
        profile.wishlist.remove(book)
        messages.success(request, f'Removed from wishlist.')
    else:
        profile.wishlist.add(book)
        messages.success(request, f'Added to wishlist.')
    return redirect(request.META.get('HTTP_REFERER', 'home'))


@login_required
def wishlist(request):
    profile = get_or_create_profile(request.user)
    books = profile.wishlist.all()
    return render(request, 'store/wishlist.html', {'books': books})


# ─── Checkout & Payment ───────────────────────────────────────────────────────

@login_required
def checkout(request):
    cart_obj, _ = Cart.objects.get_or_create(user=request.user)
    if not cart_obj.items.exists():
        messages.warning(request, 'Your cart is empty.')
        return redirect('cart')

    profile = get_or_create_profile(request.user)

    if request.method == 'POST':
        payment_method = request.POST.get('payment_method', 'cod')
        order = Order.objects.create(
            user=request.user,
            total_amount=cart_obj.total,
            payment_method=payment_method,
            payment_status='paid' if payment_method == 'card' else 'pending',
            shipping_name=request.POST.get('full_name'),
            shipping_email=request.POST.get('email'),
            shipping_phone=request.POST.get('phone'),
            shipping_address=request.POST.get('address'),
            shipping_city=request.POST.get('city'),
            shipping_country=request.POST.get('country', 'Nepal'),
        )

        for item in cart_obj.items.all():
            OrderItem.objects.create(
                order=order,
                book=item.book,
                title=item.book.title,
                author=item.book.author,
                price=item.book.price,
                quantity=item.quantity,
            )
            # Update stock & sales count
            item.book.stock = max(0, item.book.stock - item.quantity)
            item.book.sales_count += item.quantity
            item.book.save()

        cart_obj.items.all().delete()
        messages.success(request, f'Order #{order.id} placed successfully!')
        return redirect('order_confirmation', order_id=order.id)

    from django.conf import settings
    context = {
        'cart': cart_obj,
        'profile': profile,
        'stripe_key': getattr(settings, 'STRIPE_PUBLISHABLE_KEY', ''),
    }
    return render(request, 'store/checkout.html', context)


@login_required
def order_confirmation(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    return render(request, 'store/order_confirmation.html', {'order': order})


@login_required
def order_history(request):
    orders = Order.objects.filter(user=request.user).prefetch_related('items')
    return render(request, 'store/order_history.html', {'orders': orders})


@login_required
def order_detail(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    return render(request, 'store/order_detail.html', {'order': order})


# ─── User Profile ─────────────────────────────────────────────────────────────

@login_required
def profile(request):
    prof = get_or_create_profile(request.user)
    if request.method == 'POST':
        u = request.user
        u.first_name = request.POST.get('first_name', u.first_name)
        u.last_name = request.POST.get('last_name', u.last_name)
        u.email = request.POST.get('email', u.email)
        u.save()
        prof.phone = request.POST.get('phone', prof.phone)
        prof.address = request.POST.get('address', prof.address)
        prof.city = request.POST.get('city', prof.city)
        prof.country = request.POST.get('country', prof.country)
        prof.save()
        messages.success(request, 'Profile updated successfully.')
        return redirect('profile')
    return render(request, 'store/profile.html', {'prof': prof})


# ─── Admin Dashboard ──────────────────────────────────────────────────────────

@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_dashboard(request):
    total_orders = Order.objects.count()
    total_revenue = Order.objects.filter(payment_status='paid').aggregate(
        total=Sum('total_amount'))['total'] or 0
    total_books = Book.objects.count()
    total_users = User.objects.filter(is_staff=False).count()

    # Revenue last 7 days
    seven_days_ago = timezone.now() - timedelta(days=7)
    recent_orders = Order.objects.filter(created_at__gte=seven_days_ago)

    # Fast selling predictions
    fast_selling = Book.objects.order_by('-sales_count')[:10]
    low_stock = Book.objects.filter(stock__lt=10).order_by('stock')[:10]
    pending_orders = Order.objects.filter(status='pending').select_related('user')[:10]

    # Category sales
    cat_sales = Category.objects.annotate(
        total_sales=Sum('books__sales_count')
    ).order_by('-total_sales')[:5]

    # Monthly sales data for chart
    from django.db.models.functions import TruncMonth
    monthly_sales = Order.objects.filter(
        payment_status='paid',
        created_at__gte=timezone.now() - timedelta(days=180)
    ).annotate(month=TruncMonth('created_at')).values('month').annotate(
        total=Sum('total_amount'), count=Count('id')
    ).order_by('month')

    context = {
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'total_books': total_books,
        'total_users': total_users,
        'fast_selling': fast_selling,
        'low_stock': low_stock,
        'pending_orders': pending_orders,
        'cat_sales': cat_sales,
        'monthly_sales': list(monthly_sales),
        'recent_orders': Order.objects.select_related('user').order_by('-created_at')[:5],
    }
    return render(request, 'store/admin_dashboard.html', context)


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_books(request):
    books = Book.objects.select_related('category').order_by('-created_at')
    return render(request, 'store/admin_books.html', {'books': books})


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_add_book(request):
    categories = Category.objects.all()
    if request.method == 'POST':
        book = Book.objects.create(
            title=request.POST['title'],
            author=request.POST['author'],
            isbn=request.POST['isbn'],
            category_id=request.POST.get('category') or None,
            description=request.POST['description'],
            price=request.POST['price'],
            stock=request.POST['stock'],
            pages=request.POST.get('pages') or None,
            language=request.POST.get('language', 'English'),
            is_featured=request.POST.get('is_featured') == 'on',
        )
        if 'cover_image' in request.FILES:
            book.cover_image = request.FILES['cover_image']
            book.save()
        messages.success(request, f'Book "{book.title}" added successfully!')
        return redirect('admin_books')
    return render(request, 'store/admin_add_book.html', {'categories': categories})


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_edit_book(request, pk):
    book = get_object_or_404(Book, pk=pk)
    categories = Category.objects.all()
    if request.method == 'POST':
        book.title = request.POST['title']
        book.author = request.POST['author']
        book.isbn = request.POST['isbn']
        book.category_id = request.POST.get('category') or None
        book.description = request.POST['description']
        book.price = request.POST['price']
        book.stock = request.POST['stock']
        book.pages = request.POST.get('pages') or None
        book.language = request.POST.get('language', 'English')
        book.is_featured = request.POST.get('is_featured') == 'on'
        if 'cover_image' in request.FILES:
            book.cover_image = request.FILES['cover_image']
        book.save()
        messages.success(request, 'Book updated.')
        return redirect('admin_books')
    return render(request, 'store/admin_edit_book.html', {'book': book, 'categories': categories})


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_delete_book(request, pk):
    book = get_object_or_404(Book, pk=pk)
    book.delete()
    messages.success(request, 'Book deleted.')
    return redirect('admin_books')


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_orders(request):
    orders = Order.objects.select_related('user').prefetch_related('items').order_by('-created_at')
    status_filter = request.GET.get('status')
    if status_filter:
        orders = orders.filter(status=status_filter)
    return render(request, 'store/admin_orders.html', {'orders': orders, 'status_filter': status_filter})


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_update_order(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    if request.method == 'POST':
        order.status = request.POST.get('status', order.status)
        order.payment_status = request.POST.get('payment_status', order.payment_status)
        order.save()
        messages.success(request, f'Order #{order.id} updated.')
    return redirect('admin_orders')


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_users(request):
    users = User.objects.filter(is_staff=False).select_related('profile').order_by('-date_joined')
    return render(request, 'store/admin_users.html', {'users': users})


@login_required
@user_passes_test(is_admin, login_url='/admin-login/')
def admin_predictions(request):
    thirty_days_ago = timezone.now() - timedelta(days=30)

    # Recent sales
    recent_sold = (
        OrderItem.objects
        .filter(
            order__created_at__gte=thirty_days_ago,
            book__isnull=False
        )
        .values('book__id', 'book__title', 'book__author')
        .annotate(recent_qty=Sum('quantity'))
        .order_by('-recent_qty')[:15]
    )

    # Bestsellers
    bestsellers = Book.objects.order_by('-sales_count')[:10]

    # Trending views
    trending_viewed = (
        BookView.objects
        .filter(
            viewed_at__gte=thirty_days_ago,
            book__isnull=False
        )
        .values('book__id', 'book__title')
        .annotate(view_count=Count('id'))
        .order_by('-view_count')[:10]
    )

    return render(request, 'store/admin_predictions.html', {
        'recent_sold': recent_sold,
        'bestsellers': bestsellers,
        'trending_viewed': trending_viewed,
    })