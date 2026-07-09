from django.contrib import admin
from .models import Book, Category, Review, Cart, CartItem, Order, OrderItem, UserProfile, SearchHistory, BookView


@admin.register(Book)
class BookAdmin(admin.ModelAdmin):
    list_display = ['title', 'author', 'category', 'price', 'stock', 'sales_count', 'is_featured']
    list_filter = ['category', 'is_featured', 'language']
    search_fields = ['title', 'author', 'isbn']
    list_editable = ['price', 'stock', 'is_featured']


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'slug']
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ['book', 'user', 'rating', 'created_at']
    list_filter = ['rating']


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ['id', 'user', 'total_amount', 'status', 'payment_status', 'created_at']
    list_filter = ['status', 'payment_status', 'payment_method']
    list_editable = ['status', 'payment_status']


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'phone', 'city', 'is_admin_user']
    list_editable = ['is_admin_user']


admin.site.register(Cart)
admin.site.register(CartItem)
admin.site.register(OrderItem)
admin.site.register(SearchHistory)
admin.site.register(BookView)