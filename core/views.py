import csv
import json
import os
import re
from pathlib import Path
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.mail import EmailMessage
from django.shortcuts import render, get_object_or_404, redirect
from django.template.loader import render_to_string
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import reverse_lazy, reverse
from urllib.parse import urlencode
from django.contrib import messages
from django.utils import timezone
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView, TemplateView
from django.db import transaction
from django.db.models import Q, Count, Sum, Case, When, Value, IntegerField, F
from django.db.models.functions import Length
from .models import (
    Part, Company, Manufacturer, Customer, Category, Location, PartDocument,
    InventoryAdjustment,
    BOM, BOMItem, BOMSubAssembly, BOMDocument, Kit, KitItem, KitSubAssembly, Assembly, Order, OrderItem, AssemblySale, AssemblySaleItem,
    Quote, QuoteItem, Tag, Article
)
from .forms import (
    PartForm, CompanyForm, ManufacturerForm, CustomerForm, CategoryForm, LocationForm,
    PartDocumentForm, BOMForm, BOMItemForm, BOMDocumentForm, OrderForm, OrderItemForm, AssemblySaleForm,
    QuoteForm, TagForm, ArticleForm
)


def home(request):
    """
    Landing / Dashboard view for Inventory Manager.
    """
    total_parts = Part.objects.count()
    total_companies = Company.objects.count()
    total_manufacturers = Manufacturer.objects.count()
    total_customers = Customer.objects.count()
    total_categories = Category.objects.count()
    total_locations = Location.objects.count()
    total_boms = BOM.objects.count()
    total_orders = Order.objects.count()
    active_orders_qs = Order.objects.filter(status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED'])
    active_orders = active_orders_qs.count()
    active_order_items_qs = OrderItem.objects.filter(order__status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED'])
    active_order_parts = active_order_items_qs.count()
    total_on_hand = Part.objects.aggregate(total=Sum('quantity_on_hand'))['total'] or 0
    total_on_order = active_order_items_qs.aggregate(total=Sum('quantity'))['total'] or 0
    total_committed = Part.objects.aggregate(total=Sum('quantity_committed'))['total'] or 0
    total_assemblies_on_hand = BOM.objects.aggregate(total=Sum('quantity_on_hand'))['total'] or 0
    total_sales = AssemblySale.objects.count()
    total_quotes = Quote.objects.count()

    context = {
        'page_title': 'Dashboard Overview',
        'metrics': {
            'total_parts': total_parts,
            'total_companies': total_companies,
            'total_manufacturers': total_manufacturers,
            'total_customers': total_customers,
            'total_categories': total_categories,
            'total_locations': total_locations,
            'total_boms': total_boms,
            'total_assemblies_on_hand': total_assemblies_on_hand,
            'total_sales': total_sales,
            'total_quotes': total_quotes,
            'total_orders': total_orders,
            'active_orders': active_orders,
            'active_order_parts': active_order_parts,
            'total_on_hand': total_on_hand,
            'total_on_order': total_on_order,
            'total_committed': total_committed,
        },
        'recent_orders': Order.objects.select_related('supplier').order_by('-order_date', '-created_at')[:5],
        'recent_sales': AssemblySale.objects.prefetch_related('items').order_by('-invoice_date', '-created_at')[:5],
        'recent_quotes': Quote.objects.prefetch_related('items').order_by('-quote_date', '-created_at')[:5],
        'recent_boms': BOM.objects.annotate(item_count=Count('items')).order_by('-created_at')[:5],
        'recent_parts': Part.objects.select_related('company', 'category', 'location').order_by('-created_at')[:8],
        'recent_companies': Company.objects.annotate(part_count=Count('parts')).order_by('-created_at')[:5],
    }
    return render(request, 'home.html', context)


# ==============================================================================
# PERSISTENT FILTER HELPER
# ==============================================================================

def resolve_persistent_filters(request, session_key, filter_keys):
    """
    Persists filter parameters in `request.session[session_key]` until explicitly
    cleared via `?clear=1` (or `?reset=1`).
    If `?clear_filters=1` is provided (e.g. from the top navbar search), existing filters
    in the session are cleared before applying any filter parameter in GET (such as q).
    Returns a dict of `{key: str_value}` for all `filter_keys`.
    """
    if request.GET.get('clear_filters'):
        request.session.pop(session_key, None)
        saved = {}
    else:
        saved = dict(request.session.get(session_key, {}))

    if request.GET.get('clear') or request.GET.get('reset'):
        request.session.pop(session_key, None)
        return {k: '' for k in filter_keys}

    has_filter_in_get = any(k in request.GET for k in filter_keys)
    if has_filter_in_get:
        for k in filter_keys:
            if k in request.GET:
                saved[k] = (request.GET.get(k) or '').strip()
        request.session[session_key] = saved

    return {k: saved.get(k, '') for k in filter_keys}


# ==============================================================================
# PART CRUD VIEWS & CSV EXPORT
# ==============================================================================

PART_FILTER_KEYS = ['q', 'company', 'category', 'location', 'confirmed']
COUNT_SHEET_FILTER_KEYS = ['q', 'category', 'location', 'stock', 'company', 'confirmed']
ORDER_FILTER_KEYS = ['q', 'status', 'supplier']


def get_parts_filtered_queryset(request):
    """
    Applies search query, supplier, category, location, and confirmed status filters to the Part queryset.
    Persists filters in session until cleared.
    When a parent category is selected, parts in that category and all nested subcategories are returned.
    """
    filters = resolve_persistent_filters(request, 'part_list_filters', PART_FILTER_KEYS)
    qs = Part.objects.select_related('company', 'manufacturer', 'category', 'location', 'superseded_by').all()
    q = filters['q']
    company_id = filters['company']
    category_id = filters['category']
    location_id = filters['location']
    confirmed = filters['confirmed']

    if q:
        qs = qs.filter(
            Q(part_number__icontains=q) |
            Q(name__icontains=q) |
            Q(supplier_part_number__icontains=q) |
            Q(description__icontains=q) |
            Q(company__name__icontains=q)
        )
    if company_id:
        qs = qs.filter(company_id=company_id)
    if category_id:
        if category_id == 'none':
            qs = qs.filter(category__isnull=True)
        elif category_id.isdigit():
            category_ids = Category.get_family_ids(int(category_id))
            qs = qs.filter(category_id__in=category_ids)
        else:
            qs = qs.filter(category_id=category_id)
    if location_id:
        qs = qs.filter(location_id=location_id)
    if confirmed in ['true', '1']:
        qs = qs.filter(confirmed=True)
    elif confirmed in ['false', '0']:
        qs = qs.filter(confirmed=False)

    from django.db.models.functions import Length
    return qs.annotate(part_num_len=Length('part_number')).order_by('part_num_len', 'part_number', '-created_at')


def generate_parts_csv(queryset):
    """
    Generates an HTTP streaming CSV response from a Part queryset.
    """
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="parts_catalog_{timestamp}.csv"'

    writer = csv.writer(response)
    writer.writerow([
        'Part Number',
        'Name',
        'Description',
        'Supplier Part Number',
        'Company / Supplier',
        'Manufacturer',
        'Category',
        'Category Prefix',
        'Storage Location',
        'Quantity On Hand',
        'Quantity On Order',
        'Quantity Committed',
        'Quantity Available',
        'Purchased Quantity',
        'Unit Price ($)',
        'Total Price ($)',
        'Confirmed',
        'Superseded By',
        'Product URL',
        'Document URL',
        'Notes',
    ])

    for part in queryset:
        notes_text = ''
        if part.notes:
            notes_text = re.sub(r'<[^>]+>', ' ', str(part.notes)).strip()

        writer.writerow([
            part.part_number,
            part.name or '',
            part.description or '',
            part.supplier_part_number or '',
            part.company.name if part.company else '',
            part.manufacturer.name if part.manufacturer else '',
            part.category.name if part.category else '',
            part.category.get_prefix() if part.category else '',
            part.location.name if part.location else '',
            part.quantity_on_hand,
            part.quantity_on_order,
            part.quantity_committed,
            part.quantity_availible,
            part.quantity,
            f"{part.price_per:.2f}" if part.price_per is not None else '',
            f"{part.price:.2f}" if part.price is not None else '',
            'Yes' if part.confirmed else 'No',
            part.superseded_by.part_number if part.superseded_by else '',
            part.link or '',
            part.document.url if part.document else '',
            notes_text,
        ])

    return response


def part_export_csv(request):
    """
    Standalone endpoint to export parts filtered by active query parameters.
    """
    queryset = get_parts_filtered_queryset(request)
    return generate_parts_csv(queryset)


class PartListView(ListView):
    model = Part
    template_name = 'core/part_list.html'
    context_object_name = 'parts'
    paginate_by = 25

    def get_queryset(self):
        return get_parts_filtered_queryset(self.request)

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('part_list_filters', None)
            return redirect('part_list')
        if request.GET.get('export') == 'csv':
            return generate_parts_csv(self.get_queryset())
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'part_list_filters', PART_FILTER_KEYS)
        ctx['current_q'] = filters['q']
        ctx['current_company'] = filters['company']
        ctx['current_category'] = filters['category']
        ctx['current_location'] = filters['location']
        ctx['current_confirmed'] = filters['confirmed']
        ctx['companies'] = Company.objects.all()
        ctx['categories'] = Category.get_hierarchical_categories()
        ctx['locations'] = Location.objects.all()

        # Include built 900-series assemblies right in the Parts List once built
        built_asm_qs = BOM.objects.filter(
            is_archived=False
        ).filter(
            Q(quantity_on_hand__gt=0) | Q(built_assemblies__isnull=False)
        ).distinct().order_by('assembly_number', 'name')
        if filters['q']:
            q_val = filters['q']
            built_asm_qs = built_asm_qs.filter(
                Q(assembly_number__icontains=q_val) |
                Q(name__icontains=q_val) |
                Q(description__icontains=q_val)
            )
        if filters['company'] or filters['category'] or filters['location'] or filters['confirmed'] == '0':
            built_assemblies_for_parts = []
        else:
            built_assemblies_for_parts = list(built_asm_qs.prefetch_related('items__part', 'sub_assemblies__sub_assembly'))
            for asm in built_assemblies_for_parts:
                if asm.sale_price is not None:
                    asm.effective_unit_price = asm.sale_price
                    asm.is_using_build_cost = False
                else:
                    asm.effective_unit_price = asm.total_cost
                    asm.is_using_build_cost = True
                asm.total_value = asm.effective_unit_price * (asm.quantity_on_hand or 0)
        ctx['built_assemblies_for_parts'] = built_assemblies_for_parts
        ctx['total_count'] = self.get_queryset().count() + len(built_assemblies_for_parts)

        # Forward active parts filters to Count Sheet URL
        cs_params = {'from_parts': '1'}
        for k in PART_FILTER_KEYS:
            v = filters.get(k)
            if v:
                cs_params[k] = v
        ctx['count_sheet_url'] = f"{reverse('inventory_count_sheet')}?{urlencode(cs_params)}"
        return ctx


class ArticleContextMixin:
    """
    Injects `object_tags`, `linked_articles`, `tag_related_articles`,
    `add_article_url`, and inline attach/dropzone context into any taggable
    entity's DetailView context.
    """
    article_link_param = None

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        linked, tag_related = Article.split_for_object(self.object)
        ctx['linked_articles'] = linked
        ctx['tag_related_articles'] = tag_related
        ctx['object_tags'] = self.object.tags.filter(is_system=False).order_by('name')
        model_key = self.object._meta.model_name
        ctx['entity_model_key'] = model_key
        ctx['entity_pk'] = self.object.pk
        ctx['attach_article_url'] = reverse('attach_article_to_entity', args=[model_key, self.object.pk])
        ctx['all_existing_articles'] = Article.objects.exclude(
            pk__in=linked.values_list('pk', flat=True)
        ).order_by('-updated_at', 'title')[:100]
        ctx['article_type_choices'] = Article.ARTICLE_TYPES
        ctx['default_article_type'] = 'invoice' if model_key == 'order' else 'datasheet'
        if self.article_link_param:
            ctx['add_article_url'] = (
                f"{reverse('article_create')}?{self.article_link_param}={self.object.pk}"
                f"&next={self.request.path}"
            )
        return ctx


def _attach_kit_allocations(parts):
    """
    Attaches `.kit_allocations` ([{'kit': Kit, 'qty': int}, ...]), `.kitted_total`,
    and `.bin_quantity` (unkitted on-hand count in storage bin) to each Part in `parts`.
    Uses actual picked quantities from `KitItem` when present, falling back to `BOMItem`
    for legacy kits without `KitItem` rows.
    """
    part_list = list(parts)
    if not part_list:
        return part_list
    part_ids = {p.pk for p in part_list}
    active_kits = list(
        Kit.objects.filter(status='PICKED')
        .select_related('bom')
        .prefetch_related('kit_items')
        .order_by('kit_number')
    )

    legacy_bom_ids = set()
    kit_item_qty = {}
    kits_with_items = set()
    for kit in active_kits:
        kitems = list(kit.kit_items.all())
        if kitems:
            kits_with_items.add(kit.pk)
            for ki in kitems:
                if ki.part_id in part_ids and (ki.quantity_picked or 0) > 0:
                    kit_item_qty[(kit.pk, ki.part_id)] = kit_item_qty.get((kit.pk, ki.part_id), 0) + ki.quantity_picked
        else:
            legacy_bom_ids.add(kit.bom_id)

    bom_part_qty = {}
    if legacy_bom_ids:
        for bi in BOMItem.objects.filter(bom_id__in=legacy_bom_ids, part_id__in=part_ids):
            bom_part_qty[(bi.bom_id, bi.part_id)] = bom_part_qty.get((bi.bom_id, bi.part_id), 0) + (bi.quantity or 0)

    alloc_by_part = {pid: [] for pid in part_ids}
    for kit in active_kits:
        for pid in part_ids:
            if kit.pk in kits_with_items:
                qty = kit_item_qty.get((kit.pk, pid), 0)
            else:
                qty = bom_part_qty.get((kit.bom_id, pid), 0)
            if qty > 0:
                alloc_by_part[pid].append({'kit': kit, 'qty': qty})

    for p in part_list:
        allocs = alloc_by_part.get(p.pk, [])
        p.kit_allocations = allocs
        kitted_total = sum(a['qty'] for a in allocs)
        p.kitted_total = kitted_total
        p.bin_quantity = max(0, (p.quantity_on_hand or 0) - kitted_total)
    return part_list


class PartDetailView(ArticleContextMixin, DetailView):
    model = Part
    template_name = 'core/part_detail.html'
    context_object_name = 'part'
    article_link_param = 'part'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        _attach_kit_allocations([self.object])
        ctx['documents'] = self.object.documents.all()
        ctx['document_form'] = PartDocumentForm()
        if hasattr(self.object, 'assembly_bom') and self.object.assembly_bom:
            ctx['assembly_bom'] = self.object.assembly_bom
            ctx['assembly_documents'] = self.object.assembly_bom.documents.all()
        target_boms = list(self.object.target_boms.order_by('is_archived', '-revision', 'assembly_number'))
        ctx['target_boms'] = target_boms
        ctx['active_target_bom'] = next((b for b in target_boms if not b.is_archived), None)
        ctx['built_units'] = list(
            self.object.built_assembly_records.select_related('kit', 'bom').order_by('-created_at')
        )
        ctx['active_kits'] = list(
            Kit.objects.filter(bom__in=target_boms, status='PICKED').select_related('bom').order_by('kit_number')
        ) if target_boms else []
        ctx['order_items'] = (
            self.object.order_items
            .select_related('order', 'order__supplier')
            .order_by('-order__order_date', '-created_at')
        )

        # Build Transaction & Movement Journal from easyaudit CRUDEvent
        journal_entries = []
        try:
            import json
            from django.contrib.contenttypes.models import ContentType
            from easyaudit.models import CRUDEvent

            part_ct = ContentType.objects.get_for_model(Part)
            events = (
                CRUDEvent.objects.filter(content_type=part_ct, object_id=str(self.object.pk))
                .select_related('user')
                .order_by('-datetime', '-id')[:50]
            )
            field_labels = {
                'quantity_on_hand': 'On Hand',
                'quantity_on_order': 'On Order',
                'quantity_committed': 'Committed (Kit)',
                'quantity_availible': 'Available',
                'price_per': 'Unit Price ($)',
                'price': 'Package Price ($)',
                'quantity': 'Pkg Qty',
            }
            for ev in events:
                if ev.event_type == CRUDEvent.CREATE:
                    journal_entries.append({
                        'datetime': ev.datetime,
                        'action': 'Part Created',
                        'badge_class': 'bg-success-subtle text-success border-success-subtle',
                        'changes': [f"Initial catalog record created (On Hand: {self.object.quantity_on_hand})"],
                        'user': ev.user.username if ev.user else 'System',
                    })
                elif ev.event_type == CRUDEvent.UPDATE and ev.changed_fields:
                    try:
                        changed = json.loads(ev.changed_fields)
                    except Exception:
                        changed = {}
                    if not isinstance(changed, dict):
                        continue

                    change_descriptions = []
                    for f_key, label in field_labels.items():
                        if f_key in changed and isinstance(changed[f_key], list) and len(changed[f_key]) == 2:
                            old_v, new_v = changed[f_key][0], changed[f_key][1]
                            if old_v != new_v:
                                change_descriptions.append(f"{label}: {old_v} → {new_v}")

                    if not change_descriptions:
                        other_keys = [k for k in changed.keys() if k != 'updated_at']
                        if other_keys:
                            change_descriptions.append(f"Updated {', '.join(other_keys)}")

                    if change_descriptions:
                        # Infer high-level movement type from the fields that changed
                        if 'quantity_on_order' in changed and 'quantity_on_hand' in changed:
                            action_label = 'Order Received'
                            badge_class = 'bg-success-subtle text-success border-success-subtle'
                        elif 'quantity_on_order' in changed:
                            action_label = 'Purchase Order'
                            badge_class = 'bg-primary-subtle text-primary border-primary-subtle'
                        elif 'quantity_committed' in changed and 'quantity_on_hand' in changed:
                            action_label = 'Kit Closed / Built'
                            badge_class = 'bg-warning-subtle text-warning-emphasis border-warning-subtle'
                        elif 'quantity_committed' in changed:
                            action_label = 'Kit Picked'
                            badge_class = 'bg-info-subtle text-info border-info-subtle'
                        elif 'quantity_on_hand' in changed:
                            action_label = 'Inventory Adjustment'
                            badge_class = 'bg-secondary-subtle text-secondary border-secondary-subtle'
                        else:
                            action_label = 'Part Updated'
                            badge_class = 'bg-light text-dark border'

                        journal_entries.append({
                            'datetime': ev.datetime,
                            'action': action_label,
                            'badge_class': badge_class,
                            'changes': change_descriptions,
                            'user': ev.user.username if ev.user else 'System',
                        })
        except Exception:
            pass

        # Incorporate dedicated InventoryAdjustment records with their mandatory reasons
        try:
            adjustments = list(self.object.adjustments.select_related('user').all())
            ctx['adjustments'] = adjustments
            for adj in adjustments:
                sign = f"+{adj.delta}" if adj.delta > 0 else str(adj.delta)
                journal_entries.append({
                    'datetime': adj.created_at,
                    'action': 'Inventory Adjustment',
                    'badge_class': 'bg-secondary-subtle text-secondary border-secondary-subtle',
                    'changes': [
                        f"On Hand: {adj.old_quantity} → {adj.new_quantity} ({sign})",
                        f"Reason: {adj.reason}"
                    ],
                    'user': adj.user.username if adj.user else 'System',
                })
        except Exception:
            ctx['adjustments'] = []

        journal_entries.sort(key=lambda x: x.get('datetime') or timezone.now(), reverse=True)
        ctx['journal_entries'] = journal_entries
        ctx['all_categories'] = Category.objects.all().order_by('prefix', 'name')
        return ctx


class PartCreateView(CreateView):
    model = Part
    form_class = PartForm
    template_name = 'core/part_form.html'
    success_url = reverse_lazy('part_list')

    def get_initial(self):
        initial = super().get_initial()
        duplicate_id = self.request.GET.get('duplicate') or self.request.GET.get('from')
        if duplicate_id:
            try:
                source = Part.objects.get(pk=duplicate_id)
                next_pn = Part.generate_next_part_number(source.category) if source.category else Part.generate_next_part_number('PART')
                initial.update({
                    'part_number': next_pn,
                    'name': source.name,
                    'description': source.description,
                    'company': source.company_id,
                    'manufacturer': source.manufacturer_id,
                    'category': source.category_id,
                    'location': source.location_id,
                    'supplier_part_number': source.supplier_part_number,
                    'superseded_by': source.superseded_by_id,
                    'quantity_on_hand': 0,
                    'quantity_on_order': 0,
                    'quantity_committed': 0,
                    'quantity_availible': 0,
                    'quantity': source.quantity,
                    'price_per': source.price_per,
                    'price': source.price,
                    'confirmed': source.confirmed,
                    'link': source.link,
                    'notes': source.notes,
                })
            except (Part.DoesNotExist, ValueError):
                pass
        return initial

    def form_valid(self, form):
        response = super().form_valid(form)
        _attach_entity_form_document(self.request, self.object, 'parts', default_type='datasheet')
        messages.success(self.request, f"Part '{self.object}' was created successfully!")
        return response


class PartDuplicateView(CreateView):
    """
    Creates a new part pre-filled with all specifications and details
    from an existing part, with a newly generated part number ready to save.
    """
    model = Part
    form_class = PartForm
    template_name = 'core/part_form.html'
    success_url = reverse_lazy('part_list')

    def get_source_part(self):
        return get_object_or_404(Part, pk=self.kwargs['pk'])

    def get_initial(self):
        initial = super().get_initial()
        source = self.get_source_part()
        next_pn = Part.generate_next_part_number(source.category) if source.category else Part.generate_next_part_number('PART')
        initial.update({
            'part_number': next_pn,
            'name': source.name,
            'description': source.description,
            'company': source.company_id,
            'manufacturer': source.manufacturer_id,
            'category': source.category_id,
            'location': source.location_id,
            'supplier_part_number': source.supplier_part_number,
            'superseded_by': source.superseded_by_id,
            'quantity_on_hand': 0,
            'quantity_on_order': 0,
            'quantity_committed': 0,
            'quantity_availible': 0,
            'quantity': source.quantity,
            'price_per': source.price_per,
            'price': source.price,
            'confirmed': source.confirmed,
            'link': source.link,
            'notes': source.notes,
        })
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['source_part'] = self.get_source_part()
        ctx['is_duplicate'] = True
        return ctx

    def form_valid(self, form):
        source = self.get_source_part()
        self.object = form.save(commit=False)
        # If no new document uploaded, inherit document from source part if available
        if not form.cleaned_data.get('document') and source.document:
            self.object.document = source.document
        self.object.save()
        form.save_m2m()

        # Clone associated PartDocuments if any
        for doc in source.documents.all():
            PartDocument.objects.create(
                part=self.object,
                title=doc.title,
                document_type=doc.document_type,
                file=doc.file,
                external_url=doc.external_url,
                notes=doc.notes,
            )

        messages.success(self.request, f"Part '{self.object}' was successfully duplicated from '{source}'!")
        return HttpResponseRedirect(self.get_success_url())


class PartUpdateView(ArticleContextMixin, UpdateView):
    model = Part
    form_class = PartForm
    template_name = 'core/part_form.html'
    success_url = reverse_lazy('part_list')
    article_link_param = 'part'

    def form_valid(self, form):
        old_part = Part.objects.get(pk=self.get_object().pk)
        old_on_hand = old_part.quantity_on_hand or 0
        old_superseded_by_id = old_part.superseded_by_id
        old_category_id = old_part.category_id
        old_part_number = old_part.part_number
        response = super().form_valid(form)
        new_on_hand = self.object.quantity_on_hand or 0
        if new_on_hand != old_on_hand:
            reason = (form.cleaned_data.get('adjustment_reason') or '').strip()
            InventoryAdjustment.objects.create(
                part=self.object,
                old_quantity=old_on_hand,
                new_quantity=new_on_hand,
                delta=new_on_hand - old_on_hand,
                reason=reason or "Manual stock adjustment via part edit",
                user=self.request.user if self.request.user.is_authenticated else None,
            )
        if self.object.category_id != old_category_id and self.object.part_number != old_part_number:
            cat_name = self.object.category.name if self.object.category else "Uncategorized"
            messages.info(
                self.request,
                f"Component moved to category '{cat_name}'. Automatically assigned new part number '{self.object.part_number}' (formerly '{old_part_number}')."
            )
        if self.object.superseded_by_id and self.object.superseded_by_id != old_superseded_by_id:
            updated_count = self.object.propagate_supersession()
            if updated_count > 0:
                messages.info(
                    self.request,
                    f"Part '{self.object.part_number}' is superseded by '{self.object.superseded_by.part_number}'. "
                    f"Automatically updated {updated_count} BOM item(s) and associated kit commitments to use '{self.object.superseded_by.part_number}'."
                )
        messages.success(self.request, f"Part '{self.object}' was updated successfully!")
        return response


class PartDeleteView(DeleteView):
    model = Part
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('part_list')

    def delete(self, request, *args, **kwargs):
        part = self.get_object()
        messages.success(request, f"Part '{part}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)




def part_move_category_action(request, pk):
    """
    POST action to move a part to a new category, automatically finding and assigning
    the next available sequential part number for that category.
    """
    if request.method != 'POST':
        return redirect('part_detail', pk=pk)

    part = get_object_or_404(Part.objects.select_related('category'), pk=pk)
    target_cat_id = (request.POST.get('target_category') or '').strip()
    if not target_cat_id or not target_cat_id.isdigit():
        messages.error(request, "Please select a target category.")
        return redirect('part_detail', pk=pk)

    target_category = get_object_or_404(Category, pk=int(target_cat_id))
    old_cat_name = part.category.name if part.category else "Uncategorized"
    old_pn = part.part_number

    custom_pn = (request.POST.get('custom_part_number') or '').strip()
    if custom_pn:
        new_pn = custom_pn
    else:
        new_pn = Part.generate_next_part_number(target_category)

    with transaction.atomic():
        part.category = target_category
        part.part_number = new_pn
        part.save(update_fields=['category', 'part_number', 'updated_at'])

    messages.success(
        request,
        f"Moved '{part.name or part.description or old_pn}' from '{old_cat_name}' to '{target_category.name}'. "
        f"Assigned new part number '{new_pn}' (formerly '{old_pn}')."
    )

    next_url = request.POST.get('next') or reverse('part_detail', kwargs={'pk': pk})
    return redirect(next_url)



# ==============================================================================
# COMPANY CRUD VIEWS
# ==============================================================================

class CompanyListView(ListView):
    model = Company
    template_name = 'core/company_list.html'
    context_object_name = 'companies'
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('company_list_filters', None)
            return redirect('company_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'company_list_filters', ['q'])
        qs = Company.objects.annotate(parts_count=Count('parts')).all()
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(name__icontains=q) |
                Q(contact_name__icontains=q) |
                Q(email__icontains=q) |
                Q(account_number__icontains=q)
            )
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'company_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        ctx['total_count'] = self.get_queryset().count()
        return ctx


class CompanyDetailView(ArticleContextMixin, DetailView):
    model = Company
    template_name = 'core/company_detail.html'
    context_object_name = 'company'
    article_link_param = 'company'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['parts'] = self.object.parts.select_related('category', 'location').all()
        ctx['supplier_orders'] = list(
            self.object.orders.prefetch_related('items').order_by('-order_date', '-id')
        )
        return ctx


class CompanyCreateView(CreateView):
    model = Company
    form_class = CompanyForm
    template_name = 'core/company_form.html'
    success_url = reverse_lazy('company_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Company '{self.object.name}' was created successfully!")
        return response


class CompanyUpdateView(UpdateView):
    model = Company
    form_class = CompanyForm
    template_name = 'core/company_form.html'
    success_url = reverse_lazy('company_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Company '{self.object.name}' was updated successfully!")
        return response


class CompanyDeleteView(DeleteView):
    model = Company
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('company_list')

    def delete(self, request, *args, **kwargs):
        company = self.get_object()
        messages.success(request, f"Company '{company.name}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)


# ==============================================================================
# SETUP & DIRECTORY HUB + CUSTOMER CRUD VIEWS
# ==============================================================================

def setup_directory(request):
    """
    Central Setup & Directory hub for foundational reference data outside the
    daily workflow: Categories, Suppliers (Companies), Manufacturers, Customers,
    and Storage Locations.
    """
    context = {
        'page_title': 'Setup & Directory',
        'counts': {
            'categories': Category.objects.count(),
            'companies': Company.objects.count(),
            'manufacturers': Manufacturer.objects.count(),
            'customers': Customer.objects.count(),
            'locations': Location.objects.count(),
            'articles': Article.objects.count(),
            'tags': Tag.objects.filter(is_system=False).count(),
        },
        'recent_categories': Category.objects.select_related('parent').order_by(Length('prefix'), 'prefix', 'name')[:6],
        'recent_companies': Company.objects.order_by('name')[:6],
        'recent_manufacturers': Manufacturer.objects.order_by('name')[:6],
        'recent_customers': Customer.objects.order_by('name')[:6],
        'recent_locations': Location.objects.order_by('name')[:6],
        'recent_articles': Article.objects.prefetch_related('tags').order_by('-updated_at')[:6],
        'recent_tags': Tag.objects.filter(is_system=False).order_by('name')[:12],
    }
    return render(request, 'core/setup_directory.html', context)


class CustomerListView(ListView):
    model = Customer
    template_name = 'core/customer_list.html'
    context_object_name = 'customers'
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('customer_list_filters', None)
            return redirect('customer_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'customer_list_filters', ['q'])
        qs = Customer.objects.all()
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(name__icontains=q) |
                Q(contact_name__icontains=q) |
                Q(email__icontains=q) |
                Q(phone__icontains=q)
            )
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'customer_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        ctx['total_count'] = self.get_queryset().count()
        return ctx


class CustomerDetailView(ArticleContextMixin, DetailView):
    model = Customer
    template_name = 'core/customer_detail.html'
    context_object_name = 'customer'
    article_link_param = 'customer'


class CustomerCreateView(CreateView):
    model = Customer
    form_class = CustomerForm
    template_name = 'core/customer_form.html'
    success_url = reverse_lazy('customer_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Customer '{self.object.name}' was created successfully!")
        return response


class CustomerUpdateView(UpdateView):
    model = Customer
    form_class = CustomerForm
    template_name = 'core/customer_form.html'
    success_url = reverse_lazy('customer_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Customer '{self.object.name}' was updated successfully!")
        return response


class CustomerDeleteView(DeleteView):
    model = Customer
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('customer_list')

    def delete(self, request, *args, **kwargs):
        customer = self.get_object()
        messages.success(request, f"Customer '{customer.name}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)


# ==============================================================================
# MANUFACTURER CRUD VIEWS
# ==============================================================================

class ManufacturerListView(ListView):
    model = Manufacturer
    template_name = 'core/manufacturer_list.html'
    context_object_name = 'manufacturers'
    paginate_by = 25

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('manufacturer_list_filters', None)
            return redirect('manufacturer_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'manufacturer_list_filters', ['q'])
        qs = Manufacturer.objects.annotate(parts_count=Count('parts')).all()
        q = filters['q']
        if q:
            qs = qs.filter(name__icontains=q)
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'manufacturer_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        return ctx


class ManufacturerDetailView(ArticleContextMixin, DetailView):
    model = Manufacturer
    template_name = 'core/manufacturer_detail.html'
    context_object_name = 'manufacturer'
    article_link_param = 'manufacturer'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['parts'] = self.object.parts.select_related('company', 'category', 'location').all()
        return ctx


class ManufacturerCreateView(CreateView):
    model = Manufacturer
    form_class = ManufacturerForm
    template_name = 'core/manufacturer_form.html'
    success_url = reverse_lazy('manufacturer_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Manufacturer '{self.object.name}' was created successfully!")
        return response


class ManufacturerUpdateView(UpdateView):
    model = Manufacturer
    form_class = ManufacturerForm
    template_name = 'core/manufacturer_form.html'
    success_url = reverse_lazy('manufacturer_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Manufacturer '{self.object.name}' was updated successfully!")
        return response


class ManufacturerDeleteView(DeleteView):
    model = Manufacturer
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('manufacturer_list')

    def delete(self, request, *args, **kwargs):
        mfg = self.get_object()
        messages.success(request, f"Manufacturer '{mfg.name}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)




# ==============================================================================
# CATEGORY CRUD VIEWS
# ==============================================================================

class CategoryListView(ListView):
    model = Category
    template_name = 'core/category_list.html'
    context_object_name = 'categories'

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('category_list_filters', None)
            return redirect('category_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'category_list_filters', ['q'])
        qs = Category.objects.select_related('parent').annotate(
            parts_count=Count('parts'),
            empty_prefix=Case(
                When(prefix='', then=Value(1)),
                When(prefix__isnull=True, then=Value(1)),
                default=Value(0),
                output_field=IntegerField()
            )
        ).all()
        q = filters['q']
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(prefix__icontains=q) | Q(description__icontains=q))
        return qs.order_by('empty_prefix', Length('prefix'), 'prefix', 'name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'category_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        return ctx


class CategoryDetailView(ArticleContextMixin, DetailView):
    model = Category
    template_name = 'core/category_detail.html'
    context_object_name = 'category'
    article_link_param = 'category'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['parts'] = self.object.parts.select_related('company', 'location').all()
        ctx['all_categories'] = Category.objects.exclude(pk=self.object.pk).order_by('prefix', 'name')
        return ctx


class CategoryCreateView(CreateView):
    model = Category
    form_class = CategoryForm
    template_name = 'core/category_form.html'
    success_url = reverse_lazy('category_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Category '{self.object.name}' was created successfully!")
        return response


class CategoryUpdateView(UpdateView):
    model = Category
    form_class = CategoryForm
    template_name = 'core/category_form.html'
    success_url = reverse_lazy('category_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Category '{self.object.name}' was updated successfully!")
        return response


class CategoryDeleteView(DeleteView):
    model = Category
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('category_list')

    def delete(self, request, *args, **kwargs):
        cat = self.get_object()
        messages.success(request, f"Category '{cat.name}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)




def category_next_part_number_json(request, pk):
    """
    GET endpoint returning the next sequential part number and prefix for a given category.
    """
    category = get_object_or_404(Category, pk=pk)
    next_pn = Part.generate_next_part_number(category)
    prefix = category.get_prefix()
    return JsonResponse({
        'status': 'ok',
        'category_id': category.pk,
        'category_name': category.name,
        'prefix': prefix,
        'next_part_number': next_pn,
    })


def category_next_prefix_json(request, pk):
    """
    GET endpoint returning the next suggested subcategory prefix under a parent category.
    """
    parent = get_object_or_404(Category, pk=pk)
    next_prefix = Category.generate_next_prefix(parent)
    return JsonResponse({
        'status': 'ok',
        'parent_id': parent.pk,
        'parent_name': parent.name,
        'parent_prefix': parent.get_prefix(),
        'suggested_prefix': next_prefix,
    })



# ==============================================================================
# LOCATION CRUD VIEWS
# ==============================================================================

class LocationListView(ListView):
    model = Location
    template_name = 'core/location_list.html'
    context_object_name = 'locations'
    paginate_by = 25

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('location_list_filters', None)
            return redirect('location_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'location_list_filters', ['q'])
        qs = Location.objects.annotate(parts_count=Count('parts')).all()
        q = filters['q']
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(description__icontains=q))
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'location_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        return ctx


class LocationDetailView(ArticleContextMixin, DetailView):
    model = Location
    template_name = 'core/location_detail.html'
    context_object_name = 'location'
    article_link_param = 'location'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['parts'] = self.object.parts.select_related('company', 'category').all()
        return ctx


class LocationCreateView(CreateView):
    model = Location
    form_class = LocationForm
    template_name = 'core/location_form.html'
    success_url = reverse_lazy('location_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Location '{self.object.name}' was created successfully!")
        return response


class LocationUpdateView(UpdateView):
    model = Location
    form_class = LocationForm
    template_name = 'core/location_form.html'
    success_url = reverse_lazy('location_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Location '{self.object.name}' was updated successfully!")
        return response


class LocationDeleteView(DeleteView):
    model = Location
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('location_list')

    def delete(self, request, *args, **kwargs):
        loc = self.get_object()
        messages.success(request, f"Location '{loc.name}' was deleted successfully.")
        return super().delete(request, *args, **kwargs)




# ==============================================================================
# PART DOCUMENT / SCAN / ARTICLE VIEWS
# ==============================================================================

class PartDocumentCreateView(CreateView):
    model = PartDocument
    form_class = PartDocumentForm
    template_name = 'core/part_document_form.html'

    def get_part(self):
        return get_object_or_404(Part, pk=self.kwargs['part_pk'])

    def form_valid(self, form):
        form.instance.part = self.get_part()
        response = super().form_valid(form)
        messages.success(self.request, f"Document '{self.object.title}' added to Part {self.object.part.part_number}!")
        return response

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['part'] = self.get_part()
        return ctx

    def get_success_url(self):
        return reverse('part_detail', kwargs={'pk': self.kwargs['part_pk']})


class PartDocumentDetailView(DetailView):
    model = PartDocument
    template_name = 'core/part_document_detail.html'
    context_object_name = 'document'


class PartDocumentUpdateView(UpdateView):
    model = PartDocument
    form_class = PartDocumentForm
    template_name = 'core/part_document_form.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['part'] = self.object.part
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Document '{self.object.title}' updated successfully!")
        return response

    def get_success_url(self):
        return reverse('part_detail', kwargs={'pk': self.object.part.pk})


class PartDocumentDeleteView(DeleteView):
    model = PartDocument
    template_name = 'core/confirm_delete.html'

    def form_valid(self, form):
        messages.success(self.request, f"Document '{self.object.title}' was deleted.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('part_detail', kwargs={'pk': self.object.part.pk})


# ==============================================================================
# BOM / ASSEMBLY / KIT DOCUMENT, SCHEMATIC & VIDEO VIEWS
# ==============================================================================

class BOMDocumentCreateView(CreateView):
    """
    Add a document, schematic, or YouTube video link for a BOM / Assembly / Kit.
    """
    model = BOMDocument
    form_class = BOMDocumentForm
    template_name = 'core/bom_document_form.html'

    def get_bom(self):
        return get_object_or_404(BOM, pk=self.kwargs['bom_pk'])

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['bom'] = self.get_bom()
        ctx['next'] = self.request.GET.get('next') or self.request.POST.get('next', '')
        return ctx

    def form_valid(self, form):
        bom = self.get_bom()
        blocked = _reject_if_bom_frozen(self.request, bom)
        if blocked:
            return blocked
        form.instance.bom = bom
        self.object = form.save()
        messages.success(
            self.request,
            f"Document '{self.object.title}' ({self.object.get_document_type_display()}) was added to {bom.name}!"
        )
        next_url = self.request.POST.get('next') or self.request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('bom_document_detail', pk=self.object.pk)


class BOMDocumentDetailView(DetailView):
    """
    Viewer page for a BOM / Assembly / Kit document:
    - Embedded YouTube player for video links
    - PDF viewer / direct download for PDF schematics
    - Image lightbox viewer for diagrams/scans
    - Notes and instructions reader
    """
    model = BOMDocument
    template_name = 'core/bom_document_detail.html'
    context_object_name = 'doc'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['bom'] = self.object.bom
        ctx['back_url'] = self.request.GET.get('next') or reverse('bom_detail', kwargs={'pk': self.object.bom.pk})
        return ctx


class BOMDocumentUpdateView(UpdateView):
    """
    Edit title, document type, file, URL, or notes for a BOM document.
    """
    model = BOMDocument
    form_class = BOMDocumentForm
    template_name = 'core/bom_document_form.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['bom'] = self.object.bom
        ctx['next'] = self.request.GET.get('next') or self.request.POST.get('next', '')
        return ctx

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, f"Document '{self.object.title}' was updated successfully!")
        next_url = self.request.POST.get('next') or self.request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('bom_document_detail', pk=self.object.pk)


class BOMDocumentDeleteView(DeleteView):
    """
    Delete a BOM document or link.
    """
    model = BOMDocument
    template_name = 'core/confirm_delete.html'

    def get_success_url(self):
        next_url = self.request.GET.get('next') or self.request.POST.get('next')
        if next_url:
            return next_url
        return reverse('bom_detail', kwargs={'pk': self.object.bom.pk})

    def form_valid(self, form):
        doc = self.get_object()
        if doc.file:
            try:
                if os.path.exists(doc.file.path):
                    os.remove(doc.file.path)
            except Exception:
                pass
        messages.success(self.request, f"Document '{doc.title}' was deleted from {doc.bom.name}.")
        return super().form_valid(form)


# ==============================================================================
# BILL OF MATERIALS (BOM) VIEWS
# ==============================================================================

class BOMListView(ListView):
    model = BOM
    template_name = 'core/bom_list.html'
    context_object_name = 'boms'
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('bom_list_filters', None)
            return redirect('bom_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'bom_list_filters', ['q'])
        qs = BOM.objects.annotate(items_count=Count('items')).all()
        show_archived = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')
        if not show_archived:
            qs = qs.filter(is_archived=False)
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(assembly_number__icontains=q) |
                Q(name__icontains=q) |
                Q(description__icontains=q)
            )
        return qs.order_by('is_archived', 'assembly_number', 'name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'bom_list_filters', ['q'])
        ctx['current_q'] = filters['q']
        ctx['show_archived'] = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')
        ctx['archived_count'] = BOM.objects.filter(is_archived=True).count()
        ctx['total_count'] = self.get_queryset().count()
        ctx['total_built_on_hand'] = BOM.objects.aggregate(total=Sum('quantity_on_hand'))['total'] or 0
        return ctx


class BOMDetailView(ArticleContextMixin, DetailView):
    model = BOM
    template_name = 'core/bom_detail.html'
    context_object_name = 'bom'
    article_link_param = 'bom'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        items = list(
            self.object.items
            .select_related('part', 'part__company', 'part__location')
            .order_by('part__part_number', 'id')
        )
        ctx['items'] = items
        sub_assemblies = list(self.object.sub_assemblies.select_related('sub_assembly').all())
        ctx['sub_assemblies'] = sub_assemblies
        ctx['item_form'] = BOMItemForm(bom=self.object)
        ctx['documents'] = list(self.object.documents.all())
        ctx['document_form'] = BOMDocumentForm()
        ctx['built_units'] = list(self.object.built_assemblies.order_by('-created_at'))
        ctx['active_kits'] = list(self.object.kits.filter(status='PICKED').order_by('kit_number'))
        if items or sub_assemblies:
            max_kits = []
            max_builds = []
            kitted_sets = []
            for item in items:
                req = item.quantity or 1
                on_hand = item.part.quantity_on_hand or 0
                committed = item.part.quantity_committed or 0
                uncommitted = max(0, on_hand - committed)
                max_kits.append(uncommitted // req)
                max_builds.append(on_hand // req)
                kitted_sets.append(committed // req)
            for sa in sub_assemblies:
                req = sa.quantity or 1
                on_hand = sa.sub_assembly.quantity_on_hand or 0
                committed = sa.sub_assembly.quantity_committed or 0
                uncommitted = max(0, on_hand - committed)
                max_kits.append(uncommitted // req)
                max_builds.append(on_hand // req)
                kitted_sets.append(committed // req)
            ctx['max_kits_available'] = min(max_kits)
            ctx['max_builds_possible'] = min(max_builds)
            ctx['kitted_sets'] = min(kitted_sets)
        else:
            ctx['max_kits_available'] = 0
            ctx['max_builds_possible'] = 0
            ctx['kitted_sets'] = 0
        ctx['available_boms'] = BOM.objects.filter(is_archived=False).exclude(pk=self.object.pk).prefetch_related('items__part').order_by('assembly_number', 'name')
        ctx['all_parts'] = Part.objects.select_related('category', 'location').order_by('part_number', 'name')
        ctx['total_component_rows'] = len(items) + len(sub_assemblies)
        est_cost = self.object.total_cost or Decimal('0.00')
        sell_price = self.object.sell_price_for_quote or Decimal('0.00')
        est_profit = sell_price - est_cost
        ctx['est_cost'] = est_cost
        ctx['sell_price'] = sell_price
        ctx['est_profit'] = est_profit
        ctx['est_margin_pct'] = (est_profit / sell_price * Decimal('100')) if sell_price > 0 else None
        return ctx


class BOMCreateView(CreateView):
    model = BOM
    form_class = BOMForm
    template_name = 'core/bom_form.html'

    def get_initial(self):
        initial = super().get_initial()
        pl = (self.request.GET.get('product_line') or 'GW_PRODUCT').strip()
        if pl not in BOM.PRODUCT_LINE_PREFIXES:
            pl = 'GW_PRODUCT'
        initial['product_line'] = pl
        full_next = BOM.generate_next_assembly_number(prefix=BOM.PRODUCT_LINE_PREFIXES[pl])
        initial['assembly_number'] = full_next.split('-', 1)[1] if '-' in full_next else full_next
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['all_parts'] = Part.objects.select_related('company', 'category').all().order_by('part_number')
        ctx['available_boms'] = BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name')
        ctx['next_assembly_number'] = BOM.generate_next_assembly_number()
        pl_meta = {}
        for key, pref in BOM.PRODUCT_LINE_PREFIXES.items():
            nxt = BOM.generate_next_assembly_number(prefix=pref)
            suffix = nxt.split('-', 1)[1] if '-' in nxt else nxt
            pl_meta[key] = {'prefix': pref, 'next_suffix': suffix}
        ctx['product_line_meta_json'] = json.dumps(pl_meta)
        return ctx

    def form_valid(self, form):
        with transaction.atomic():
            bom = form.save()
            self.object = bom

            part_ids = self.request.POST.getlist('item_part[]') or self.request.POST.getlist('item_part')
            quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
            references = self.request.POST.getlist('item_reference[]') or self.request.POST.getlist('item_reference')
            notes_list = self.request.POST.getlist('item_notes[]') or self.request.POST.getlist('item_notes')

            added_count = 0
            for i, p_id in enumerate(part_ids):
                p_str = str(p_id).strip() if p_id else ''
                if not p_str:
                    continue

                try:
                    qty = int(quantities[i]) if i < len(quantities) and str(quantities[i]).strip() else 1
                    if qty <= 0:
                        qty = 1
                except (ValueError, TypeError):
                    qty = 1

                ref = references[i].strip() if i < len(references) and references[i] else ''
                item_note = notes_list[i].strip() if i < len(notes_list) and notes_list[i] else ''

                if p_str.startswith('bom:'):
                    sub_id_str = p_str.split(':', 1)[1].strip()
                    if not sub_id_str.isdigit():
                        continue
                    sub_bom = BOM.objects.filter(pk=int(sub_id_str)).exclude(pk=bom.pk).first()
                    if not sub_bom:
                        continue
                    existing_sa = BOMSubAssembly.objects.filter(parent_bom=bom, sub_assembly=sub_bom).first()
                    if existing_sa:
                        existing_sa.quantity += qty
                        if item_note and not existing_sa.notes:
                            existing_sa.notes = item_note
                        existing_sa.save()
                    else:
                        BOMSubAssembly.objects.create(
                            parent_bom=bom,
                            sub_assembly=sub_bom,
                            quantity=qty,
                            notes=item_note,
                        )
                        added_count += 1
                    continue

                if not p_str.isdigit():
                    continue
                part = Part.objects.filter(pk=int(p_str)).first()
                if not part:
                    continue

                if part.superseded_by_id:
                    replacement = part.get_effective_replacement()
                    if replacement:
                        part = replacement

                existing_item = BOMItem.objects.filter(bom=bom, part=part).first()
                if existing_item:
                    existing_item.quantity += qty
                    if ref and not existing_item.reference:
                        existing_item.reference = ref
                    if item_note and not existing_item.notes:
                        existing_item.notes = item_note
                    existing_item.save()
                else:
                    BOMItem.objects.create(
                        bom=bom,
                        part=part,
                        quantity=qty,
                        reference=ref,
                        notes=item_note,
                    )
                    added_count += 1

            _attach_entity_form_document(self.request, bom, 'boms', default_type='sop')

            if added_count > 0:
                messages.success(
                    self.request,
                    f"BOM Assembly '{bom.name}' was created with {added_count} component(s)!"
                )
            else:
                messages.success(self.request, f"BOM Assembly '{bom.name}' was created successfully!")
            return redirect('bom_detail', pk=bom.pk)


def _reject_if_bom_frozen(request, bom):
    """Returns a redirect response if `bom` is frozen, otherwise None."""
    if bom.is_frozen:
        messages.error(
            request,
            f"BoM '{bom.name}' (Rev {bom.revision}) is frozen. Start a new revision to make changes."
        )
        return redirect('bom_detail', pk=bom.pk)
    return None


def bom_freeze_action(request, pk):
    """POST action to freeze a BoM at its current revision."""
    bom = get_object_or_404(BOM, pk=pk)
    if request.method == 'POST':
        if not bom.is_frozen:
            bom.is_frozen = True
            bom.save(update_fields=['is_frozen', 'updated_at'])
            messages.success(request, f"BoM '{bom.name}' frozen at Rev {bom.revision}.")
    return redirect('bom_detail', pk=bom.pk)


def bom_new_revision_action(request, pk):
    """
    POST action to create the next revision (Rev N+1) of a BoM as a fresh active BoM
    and archive the current revision (Rev N), cloning all component items & linked articles.
    """
    bom = get_object_or_404(BOM.objects.prefetch_related('items__part', 'articles'), pk=pk)
    if request.method != 'POST':
        return redirect('bom_detail', pk=bom.pk)

    old_rev = bom.revision or 1
    new_rev = old_rev + 1
    base_name = re.sub(r'\s*\(Rev\s+\d+\)$', '', bom.name).strip()
    base_num = re.sub(r'-R\d+$', '', bom.assembly_number or '').strip()

    with transaction.atomic():
        # Archive old revision under unique historical name & number
        arch_name = f"{base_name} (Rev {old_rev})"
        idx = 2
        while BOM.objects.exclude(pk=bom.pk).filter(name=arch_name).exists():
            arch_name = f"{base_name} (Rev {old_rev}-{idx})"
            idx += 1

        arch_num = f"{base_num}-R{old_rev}" if base_num else None
        if arch_num:
            n_idx = 2
            while BOM.objects.exclude(pk=bom.pk).filter(assembly_number=arch_num).exists():
                arch_num = f"{base_num}-R{old_rev}-{n_idx}"
                n_idx += 1

        old_items = list(bom.items.all())
        old_articles = list(bom.articles.all())

        # Detach canonical Part link from archived BoM so the new active revision can own it
        bom.name = arch_name
        bom.assembly_number = arch_num
        bom.is_archived = True
        bom.is_frozen = True
        bom.part = None
        bom.save(update_fields=['name', 'assembly_number', 'is_archived', 'is_frozen', 'part', 'updated_at'])

        # Create active new revision with canonical name & number
        new_name = base_name
        if BOM.objects.filter(name=new_name).exists():
            new_name = f"{base_name} (Rev {new_rev})"
        new_num = base_num or None
        if new_num and BOM.objects.filter(assembly_number=new_num).exists():
            new_num = None

        new_bom = BOM.objects.create(
            product_line=bom.product_line,
            category=bom.category,
            assembly_number=new_num,
            target_assembly_part=bom.target_assembly_part,
            target_assembly_number=bom.target_assembly_number,
            name=new_name,
            description=bom.description,
            sale_price=bom.sale_price,
            notes=bom.notes,
            revision=new_rev,
            is_frozen=False,
            is_archived=False,
        )

        for item in old_items:
            BOMItem.objects.create(
                bom=new_bom,
                part=item.part,
                quantity=item.quantity,
                reference=item.reference,
                notes=item.notes,
            )

        for sa in bom.sub_assemblies.select_related('sub_assembly').all():
            BOMSubAssembly.objects.create(
                parent_bom=new_bom,
                sub_assembly=sa.sub_assembly,
                quantity=sa.quantity,
                notes=sa.notes,
            )

        if old_articles:
            new_sys_tag = Tag.get_or_create_system_tag(new_bom)
            for art in old_articles:
                art.tags.add(new_sys_tag)
                art.boms.add(new_bom)

    messages.success(request, f"Created '{new_bom.name}' Rev {new_rev} and archived Rev {old_rev}.")
    return redirect('bom_detail', pk=new_bom.pk)


def bom_toggle_archive_action(request, pk):
    """POST action to archive or unarchive an Assembly / BoM."""
    bom = get_object_or_404(BOM, pk=pk)
    if request.method == 'POST':
        bom.is_archived = not bom.is_archived
        bom.save(update_fields=['is_archived', 'updated_at'])
        if bom.is_archived:
            messages.success(request, f"Assembly '{bom.assembly_number} - {bom.name}' archived.")
        else:
            messages.success(request, f"Assembly '{bom.assembly_number} - {bom.name}' restored from archive.")
    next_url = (request.POST.get('next') or '').strip()
    if next_url:
        return redirect(next_url)
    return redirect('bom_detail', pk=bom.pk)


def bom_add_sub_assembly(request, pk):
    """POST action to add another Assembly as a nested sub-assembly inside this Assembly's BoM."""
    parent_bom = get_object_or_404(BOM, pk=pk)
    if request.method == 'POST':
        sub_id = (request.POST.get('sub_assembly') or '').strip()
        try:
            qty = max(1, int((request.POST.get('quantity') or '1').strip()))
        except (ValueError, TypeError):
            qty = 1
        notes = (request.POST.get('notes') or '').strip()
        if not sub_id.isdigit():
            messages.error(request, "Please choose a Sub-Assembly to add.")
            return redirect('bom_detail', pk=parent_bom.pk)
        sub_bom = get_object_or_404(BOM, pk=int(sub_id))
        if sub_bom.pk == parent_bom.pk:
            messages.error(request, "An assembly cannot include itself as a sub-assembly.")
            return redirect('bom_detail', pk=parent_bom.pk)
        existing = BOMSubAssembly.objects.filter(parent_bom=parent_bom, sub_assembly=sub_bom).first()
        if existing:
            existing.quantity += qty
            if notes and not existing.notes:
                existing.notes = notes
            existing.save()
            messages.success(request, f"Updated {sub_bom.assembly_number} ({sub_bom.name}) quantity to {existing.quantity}.")
        else:
            BOMSubAssembly.objects.create(
                parent_bom=parent_bom,
                sub_assembly=sub_bom,
                quantity=qty,
                notes=notes,
            )
            messages.success(request, f"Added {qty}x {sub_bom.assembly_number} ({sub_bom.name}) to '{parent_bom.name}'.")
    return redirect('bom_detail', pk=parent_bom.pk)


def bom_remove_sub_assembly(request, pk, sub_pk):
    """POST action to remove a nested sub-assembly from this Assembly's BoM."""
    parent_bom = get_object_or_404(BOM, pk=pk)
    sa = get_object_or_404(BOMSubAssembly, pk=sub_pk, parent_bom=parent_bom)
    if request.method == 'POST':
        name = f"{sa.sub_assembly.assembly_number} ({sa.sub_assembly.name})"
        sa.delete()
        messages.success(request, f"Removed sub-assembly {name} from '{parent_bom.name}'.")
    return redirect('bom_detail', pk=parent_bom.pk)


def bom_pick_list(request, pk):
    """Printable pick list for pulling a kit from a BoM."""
    bom = get_object_or_404(BOM, pk=pk)
    items = bom.items.select_related('part', 'part__location', 'part__company').order_by('part__part_number', 'id')
    return render(request, 'core/bom_pick_list.html', {'bom': bom, 'items': items})


class BOMUpdateView(UpdateView):
    model = BOM
    form_class = BOMForm
    template_name = 'core/bom_form.html'

    def dispatch(self, request, *args, **kwargs):
        bom = self.get_object()
        blocked = _reject_if_bom_frozen(request, bom)
        if blocked:
            return blocked
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['all_parts'] = Part.objects.select_related('company', 'category').all().order_by('part_number')
        pl_meta = {}
        for key, pref in BOM.PRODUCT_LINE_PREFIXES.items():
            nxt = BOM.generate_next_assembly_number(prefix=pref, exclude_pk=self.object.pk)
            suffix = nxt.split('-', 1)[1] if '-' in nxt else nxt
            pl_meta[key] = {'prefix': pref, 'next_suffix': suffix}
        ctx['product_line_meta_json'] = json.dumps(pl_meta)
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        _attach_entity_form_document(self.request, self.object, 'boms', default_type='sop')
        messages.success(self.request, f"BOM '{self.object.name}' was updated successfully!")
        return response

    def get_success_url(self):
        return reverse('bom_detail', kwargs={'pk': self.object.pk})


class BOMDeleteView(DeleteView):
    model = BOM
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('bom_list')

    def form_valid(self, form):
        messages.success(self.request, f"BOM Assembly '{self.object.name}' was deleted.")
        return super().form_valid(form)


class BOMItemCreateView(CreateView):
    model = BOMItem
    form_class = BOMItemForm

    def get_bom(self):
        return get_object_or_404(BOM, pk=self.kwargs['bom_pk'])

    def post(self, request, *args, **kwargs):
        raw_part = (request.POST.get('part') or '').strip()
        if raw_part.startswith('bom:'):
            bom = self.get_bom()
            blocked = _reject_if_bom_frozen(request, bom)
            if blocked:
                return blocked
            sub_id_str = raw_part.split(':', 1)[1].strip()
            if not sub_id_str.isdigit():
                messages.error(request, "Invalid sub-assembly selection.")
                return redirect('bom_detail', pk=bom.pk)
            sub_bom = get_object_or_404(BOM, pk=int(sub_id_str))
            if sub_bom.pk == bom.pk:
                messages.error(request, "An assembly cannot contain itself as a sub-assembly.")
                return redirect('bom_detail', pk=bom.pk)
            try:
                qty = max(1, int(request.POST.get('quantity') or 1))
            except (ValueError, TypeError):
                qty = 1
            notes = (request.POST.get('notes') or '').strip()
            sa, created = BOMSubAssembly.objects.get_or_create(
                parent_bom=bom,
                sub_assembly=sub_bom,
                defaults={'quantity': qty, 'notes': notes},
            )
            if not created:
                sa.quantity += qty
                if notes and not sa.notes:
                    sa.notes = notes
                sa.save()
            messages.success(request, f"Added {qty}x {sub_bom.assembly_number} ({sub_bom.name}) to {bom.name}.")
            return redirect('bom_detail', pk=bom.pk)
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['bom'] = self.get_bom()
        return kwargs

    def form_valid(self, form):
        bom = self.get_bom()
        blocked = _reject_if_bom_frozen(self.request, bom)
        if blocked:
            return blocked
        form.instance.bom = bom
        if form.instance.part and form.instance.part.superseded_by_id:
            replacement = form.instance.part.get_effective_replacement()
            if replacement:
                form.instance.part = replacement

        part = form.instance.part
        sub_bom = getattr(part, 'assembly_bom', None)
        explode = self.request.POST.get('explode') in ('1', 'true', 'on', 'yes')

        if sub_bom and explode:
            try:
                res = bom.import_and_explode_bom(sub_bom, multiplier=form.cleaned_data.get('quantity') or 1)
                msg = f"Added and exploded {res['total_components']} component(s) from sub-assembly '{sub_bom.name}' into '{bom.name}'!"
                if res['committed_units'] > 0:
                    msg += f" (Committed {res['committed_units']} unit(s) across parts for {res['active_kits']} active kit(s))"
                messages.success(self.request, msg)
                return redirect('bom_detail', pk=bom.pk)
            except Exception as e:
                messages.error(self.request, f"Could not explode sub-assembly: {e}")
                return redirect('bom_detail', pk=bom.pk)

        # Check how many active kits this BoM already had before adding the new component
        existing_items = list(bom.items.select_related('part').all())
        if existing_items:
            active_kits = min(
                (i.part.quantity_committed or 0) // max(1, i.quantity)
                for i in existing_items
            )
        else:
            active_kits = 0

        with transaction.atomic():
            response = super().form_valid(form)
            part = self.object.part
            if active_kits > 0:
                commit_qty = (self.object.quantity or 1) * active_kits
                part.quantity_committed = (part.quantity_committed or 0) + commit_qty
                part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                messages.success(
                    self.request,
                    f"Added {part.part_number} to {bom.name} and committed {commit_qty} unit(s) for {active_kits} active kit(s)!"
                )
            else:
                messages.success(self.request, f"Added {part.part_number} to {bom.name}!")
        return response

    def form_invalid(self, form):
        for field, errs in form.errors.items():
            for err in errs:
                messages.error(self.request, f"{err}")
        return redirect('bom_detail', pk=self.kwargs['bom_pk'])

    def get_success_url(self):
        return reverse('bom_detail', kwargs={'pk': self.kwargs['bom_pk']})


def _get_bom_active_kit_count(bom, exclude_item_pk=None):
    """
    Returns the number of active kits currently committed for `bom`.
    """
    items = [
        i for i in bom.items.select_related('part').all()
        if exclude_item_pk is None or i.pk != exclude_item_pk
    ]
    if not items:
        return 0
    return min((i.part.quantity_committed or 0) // max(1, i.quantity) for i in items)


def bom_item_update_action(request, pk):
    """
    POST action to adjust a BOMItem's required quantity (or reference/notes),
    supporting mode='add', 'subtract', 'set', or 'delete'.
    Also syncs the component part's `quantity_committed` if the BoM has active kits.
    """
    if request.method != 'POST':
        return redirect('bom_list')

    item = get_object_or_404(BOMItem.objects.select_related('bom', 'part'), pk=pk)
    bom = item.bom
    blocked = _reject_if_bom_frozen(request, bom)
    if blocked:
        return blocked
    part = item.part
    bom_pk = bom.pk
    next_url = request.POST.get('next') or reverse('bom_detail', kwargs={'pk': bom_pk})
    mode = (request.POST.get('mode') or 'set').strip().lower()

    active_kits = _get_bom_active_kit_count(bom)
    old_qty = item.quantity or 1

    def _release_item_committed(qty_per_kit):
        if active_kits > 0:
            release_units = qty_per_kit * active_kits
            old_c = part.quantity_committed or 0
            part.quantity_committed = max(0, old_c - min(old_c, release_units))
            part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

    if mode == 'delete':
        with transaction.atomic():
            _release_item_committed(old_qty)
            part_num = part.part_number
            bom_name = bom.name
            item.delete()
        messages.success(request, f"Removed {part_num} from {bom_name}.")
        return redirect(next_url)

    if mode == 'add':
        new_qty = old_qty + 1
    elif mode == 'subtract':
        if old_qty <= 1:
            with transaction.atomic():
                _release_item_committed(old_qty)
                part_num = part.part_number
                bom_name = bom.name
                item.delete()
            messages.success(request, f"Removed {part_num} from {bom_name} (quantity reached 0).")
            return redirect(next_url)
        new_qty = old_qty - 1
    else:
        try:
            new_qty = int(request.POST.get('quantity', old_qty))
        except (ValueError, TypeError):
            new_qty = old_qty
        if new_qty <= 0:
            with transaction.atomic():
                _release_item_committed(old_qty)
                part_num = part.part_number
                bom_name = bom.name
                item.delete()
            messages.success(request, f"Removed {part_num} from {bom_name} (quantity set to 0).")
            return redirect(next_url)

    with transaction.atomic():
        item.quantity = new_qty
        if 'reference' in request.POST:
            item.reference = request.POST.get('reference', '').strip()
        if 'notes' in request.POST:
            item.notes = request.POST.get('notes', '').strip()
        item.save()

        if active_kits > 0 and new_qty != old_qty:
            delta_units = (new_qty - old_qty) * active_kits
            part.quantity_committed = max(0, (part.quantity_committed or 0) + delta_units)
            part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

    messages.success(
        request,
        f"Updated {part.part_number} in {bom.name}: Qty {old_qty} → {item.quantity}."
    )
    return redirect(next_url)


class BOMItemDeleteView(DeleteView):
    model = BOMItem
    template_name = 'core/confirm_delete.html'

    def dispatch(self, request, *args, **kwargs):
        item = self.get_object()
        blocked = _reject_if_bom_frozen(request, item.bom)
        if blocked:
            return blocked
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        item = self.get_object()
        bom = item.bom
        part = item.part
        active_kits = _get_bom_active_kit_count(bom)
        with transaction.atomic():
            if active_kits > 0:
                release_units = (item.quantity or 1) * active_kits
                old_c = part.quantity_committed or 0
                part.quantity_committed = max(0, old_c - min(old_c, release_units))
                part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            messages.success(self.request, f"Removed {part.part_number} from {bom.name}.")
            return super().form_valid(form)

    def get_success_url(self):
        return reverse('bom_detail', kwargs={'pk': self.object.bom.pk})


def bom_add_from_bom_action(request, pk):
    """
    POST action to add and explode an existing BoM (sub-assembly) into this BoM,
    separating out all of its constituent components.
    """
    if request.method != 'POST':
        return redirect('bom_detail', pk=pk)

    dest_bom = get_object_or_404(BOM, pk=pk)
    blocked = _reject_if_bom_frozen(request, dest_bom)
    if blocked:
        return blocked
    source_bom_id = (request.POST.get('source_bom') or '').strip()
    if not source_bom_id or not source_bom_id.isdigit():
        messages.error(request, "Please select a valid BoM to add.")
        return redirect('bom_detail', pk=pk)

    source_bom = get_object_or_404(BOM, pk=int(source_bom_id))
    if source_bom.pk == dest_bom.pk:
        messages.error(request, "Cannot add a BoM into itself.")
        return redirect('bom_detail', pk=pk)

    try:
        multiplier = int(request.POST.get('multiplier') or 1)
        if multiplier <= 0:
            multiplier = 1
    except (ValueError, TypeError):
        multiplier = 1

    try:
        result = dest_bom.import_and_explode_bom(source_bom, multiplier=multiplier)
        if result['total_components'] == 0:
            messages.warning(request, f"'{source_bom.name}' contains no components to add.")
        else:
            msg = (
                f"Successfully added and exploded {result['total_components']} component(s) "
                f"({result['added_count']} new, {result['merged_count']} merged) from '{source_bom.name}' "
                f"into '{dest_bom.name}'!"
            )
            if result['committed_units'] > 0:
                msg += f" (Committed {result['committed_units']} unit(s) across parts for {result['active_kits']} active kit(s))"
            messages.success(request, msg)
    except Exception as exc:
        messages.error(request, f"Failed to explode BoM: {exc}")

    return redirect('bom_detail', pk=pk)


def bom_item_explode_action(request, pk):
    """
    POST action to explode an existing BOMItem representing an assembly into its constituent parts.
    """
    if request.method != 'POST':
        return redirect('bom_list')

    item = get_object_or_404(BOMItem.objects.select_related('bom', 'part', 'part__assembly_bom'), pk=pk)
    bom = item.bom
    blocked = _reject_if_bom_frozen(request, bom)
    if blocked:
        return blocked
    sub_bom = getattr(item.part, 'assembly_bom', None)
    if not sub_bom:
        messages.error(request, f"Part '{item.part.part_number}' is not an assembly and cannot be exploded.")
        return redirect('bom_detail', pk=bom.pk)

    try:
        result = bom.explode_item(item)
        msg = f"Successfully exploded '{sub_bom.name}' into {result['total_components']} constituent component(s)!"
        if result['committed_units'] > 0:
            msg += f" (Committed {result['committed_units']} unit(s) across parts for {result['active_kits']} active kit(s))"
        messages.success(request, msg)
    except Exception as exc:
        messages.error(request, f"Failed to explode item: {exc}")

    return redirect('bom_detail', pk=bom.pk)


def bom_get_items_json(request, pk):
    """
    GET endpoint returning the list of constituent components for a given BoM.
    Used by dynamic front-end builders to preview and explode sub-assemblies.
    """
    bom = get_object_or_404(BOM, pk=pk)
    try:
        multiplier = int(request.GET.get('multiplier') or 1)
        if multiplier <= 0:
            multiplier = 1
    except (ValueError, TypeError):
        multiplier = 1

    components = bom.get_exploded_components(multiplier=multiplier)
    items_data = []
    for c in components:
        p = c['part']
        items_data.append({
            'part_id': p.pk,
            'part_number': p.part_number,
            'name': p.name or p.description or 'Part',
            'quantity': c['quantity'],
            'reference': c['reference'],
            'notes': c['notes'],
            'quantity_on_hand': p.quantity_on_hand or 0,
            'is_subassembly': bool(getattr(p, 'assembly_bom', None)),
        })

    return JsonResponse({
        'status': 'ok',
        'bom': {
            'id': bom.pk,
            'name': bom.name,
            'assembly_number': bom.assembly_number,
            'description': bom.description or '',
        },
        'components': items_data,
    })



# ==============================================================================
# INVENTORY COUNT SHEET & AUDIT VIEWS
# ==============================================================================

def get_count_sheet_queryset(request, session_key='count_sheet_filters'):
    """
    Returns filtered Part queryset for the Inventory Count Sheet / Take Inventory:
    Grouped by Category (by category prefix/name) and sorted by part_number.
    When a parent category is selected, parts in that category and all nested subcategories are returned.
    """
    from django.db.models.functions import Length
    filters = resolve_persistent_filters(request, session_key, COUNT_SHEET_FILTER_KEYS)
    qs = Part.objects.select_related('category', 'location', 'company', 'manufacturer').annotate(
        cat_prefix_len=Length('category__prefix'),
        part_num_len=Length('part_number')
    ).order_by(
        'cat_prefix_len', 'category__prefix', 'category__name', 'part_num_len', 'part_number'
    )

    q = filters['q']
    if q:
        qs = qs.filter(
            Q(part_number__icontains=q) |
            Q(name__icontains=q) |
            Q(description__icontains=q) |
            Q(supplier_part_number__icontains=q) |
            Q(company__name__icontains=q)
        )

    category_id = filters['category']
    if category_id:
        if category_id == 'none':
            qs = qs.filter(category__isnull=True)
        elif category_id.isdigit():
            category_ids = Category.get_family_ids(int(category_id))
            qs = qs.filter(category_id__in=category_ids)
        else:
            qs = qs.filter(category_id=category_id)

    location_id = filters['location']
    if location_id:
        if location_id == 'none':
            qs = qs.filter(location__isnull=True)
        else:
            qs = qs.filter(location_id=location_id)

    stock = filters['stock']
    if stock == 'in_stock':
        qs = qs.filter(quantity_on_hand__gt=0)
    elif stock == 'zero_stock':
        qs = qs.filter(quantity_on_hand=0)
    elif stock == 'negative':
        qs = qs.filter(quantity_on_hand__lt=0)

    company_id = filters.get('company')
    if company_id:
        qs = qs.filter(company_id=company_id)

    confirmed = filters.get('confirmed')
    if confirmed in ['true', '1']:
        qs = qs.filter(confirmed=True)
    elif confirmed in ['false', '0']:
        qs = qs.filter(confirmed=False)

    return qs


class InventoryCountSheetView(TemplateView):
    template_name = 'core/inventory_count_sheet.html'

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('count_sheet_filters', None)
            return redirect('inventory_count_sheet')
        if request.GET.get('from_parts'):
            # Clear previous count sheet filters so active parts filters apply cleanly
            request.session.pop('count_sheet_filters', None)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'count_sheet_filters', COUNT_SHEET_FILTER_KEYS)
        qs = get_count_sheet_queryset(self.request, session_key='count_sheet_filters')

        # Group parts by category while maintaining sort order
        parts_list = _attach_kit_allocations(qs)
        category_map = {}
        for part in parts_list:
            cat = part.category
            cat_id = cat.pk if cat else 'none'
            if cat_id not in category_map:
                category_map[cat_id] = {
                    'category': cat,
                    'category_name': cat.name if cat else 'Uncategorized / General Components',
                    'prefix': cat.get_prefix() if cat else '',
                    'parts': [],
                    'total_on_hand': 0,
                    'total_items': 0,
                }
            category_map[cat_id]['parts'].append(part)
            category_map[cat_id]['total_on_hand'] += (part.quantity_on_hand or 0)
            category_map[cat_id]['total_items'] += 1

        groups = list(category_map.values())
        groups.sort(key=lambda g: (len(g['prefix']), g['prefix'], g['category_name']))

        ctx['groups'] = groups
        ctx['total_parts'] = qs.count()
        ctx['total_categories'] = len(groups)
        ctx['total_on_hand'] = sum(g['total_on_hand'] for g in groups)
        ctx['categories'] = Category.get_hierarchical_categories()
        ctx['locations'] = Location.objects.all().order_by('name')
        ctx['current_category'] = filters['category']
        ctx['current_location'] = filters['location']
        ctx['current_stock'] = filters['stock']
        ctx['current_q'] = filters['q']
        ctx['current_company'] = filters.get('company', '')
        ctx['current_confirmed'] = filters.get('confirmed', '')
        if filters.get('company'):
            comp = Company.objects.filter(pk=filters['company']).first()
            ctx['company_name'] = comp.name if comp else ''
        ctx['generated_at'] = timezone.now()
        return ctx
        ctx['generated_at'] = timezone.now()
        return ctx


def inventory_count_sheet_export_csv(request):
    """
    Exports the inventory count sheet to CSV, grouped by category and sorted by part number.
    """
    qs = get_count_sheet_queryset(request)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
    response['Content-Disposition'] = f'attachment; filename="inventory_count_sheet_{timestamp}.csv"'

    writer = csv.writer(response)
    writer.writerow([
        'Category Prefix',
        'Category Name',
        'Part Number',
        'Component Name',
        'Description',
        'Location Name',
        'Location Code',
        'System On Hand',
        'Physical Count',
        'Discrepancy (+/-)',
        'Auditor Notes',
    ])

    for part in qs:
        cat_prefix = part.category.get_prefix() if part.category else ''
        cat_name = part.category.name if part.category else 'Uncategorized'
        loc_name = part.location.name if part.location else ''
        loc_code = part.location.code if part.location else ''

        writer.writerow([
            cat_prefix,
            cat_name,
            part.part_number,
            part.name or '',
            part.description or '',
            loc_name,
            loc_code,
            part.quantity_on_hand,
            '',  # Physical Count
            '',  # Discrepancy
            '',  # Notes
        ])

    return response


def inventory_count_sheet_pdf(request):
    """
    Renders and streams a high-resolution print-ready PDF version of the Inventory Count Sheet.
    Uses WeasyPrint to produce standard Letter portrait reference sheets.
    Supports ?download=1 to force attachment download vs inline browser tab view.
    """
    import weasyprint

    qs = get_count_sheet_queryset(request)
    parts_list = _attach_kit_allocations(qs)

    category_map = {}
    for part in parts_list:
        cat = part.category
        cat_id = cat.pk if cat else 'none'
        if cat_id not in category_map:
            category_map[cat_id] = {
                'category': cat,
                'category_name': cat.name if cat else 'Uncategorized / General Components',
                'prefix': cat.get_prefix() if cat else '',
                'parts': [],
                'total_on_hand': 0,
                'total_items': 0,
            }
        category_map[cat_id]['parts'].append(part)
        category_map[cat_id]['total_on_hand'] += (part.quantity_on_hand or 0)
        category_map[cat_id]['total_items'] += 1

    groups = list(category_map.values())

    context = {
        'groups': groups,
        'total_parts': qs.count(),
        'total_categories': len(groups),
        'total_on_hand': sum(g['total_on_hand'] for g in groups),
        'generated_at': timezone.now(),
        'request': request,
    }

    html_content = render_to_string('core/inventory_count_sheet_pdf.html', context)
    pdf_bytes = weasyprint.HTML(
        string=html_content,
        base_url=request.build_absolute_uri('/')
    ).write_pdf()

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
    disposition = 'attachment' if request.GET.get('download') == '1' else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="inventory_count_sheet_{timestamp}.pdf"'
    return response


# ==============================================================================
# PURCHASE ORDERS & ORDER ACTION VIEWS
# ==============================================================================

class OrderListView(ListView):
    model = Order
    template_name = 'core/order_list.html'
    context_object_name = 'orders'
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('order_list_filters', None)
            return redirect('order_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'order_list_filters', ORDER_FILTER_KEYS)
        qs = Order.objects.select_related('supplier').annotate(
            items_count=Count('items'),
            total_ordered=Sum('items__quantity'),
            total_received=Sum('items__quantity_received')
        )
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(order_number__icontains=q) |
                Q(tracking_number__icontains=q) |
                Q(carrier__icontains=q) |
                Q(supplier__name__icontains=q) |
                Q(items__part__part_number__icontains=q) |
                Q(items__part__name__icontains=q)
            ).distinct()

        status_filter = (filters['status'] or '').strip()
        if status_filter:
            if status_filter.upper() in ['ACTIVE', 'OPEN', 'IN_PROGRESS', 'EXCLUDE_CLOSED', 'ACTIVE_OPEN']:
                qs = qs.exclude(status__in=['RECEIVED', 'CANCELLED'])
            else:
                qs = qs.filter(status=status_filter)

        supplier_filter = filters['supplier']
        if supplier_filter.isdigit():
            qs = qs.filter(supplier_id=int(supplier_filter))

        return qs.order_by('-order_date', '-created_at')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'order_list_filters', ORDER_FILTER_KEYS)
        all_orders = Order.objects.all()
        ctx['total_orders_count'] = all_orders.count()
        ctx['active_orders_count'] = all_orders.filter(status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED']).count()
        ctx['received_orders_count'] = all_orders.filter(status='RECEIVED').count()
        active_items_qs = OrderItem.objects.filter(
            order__status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED']
        )
        ctx['active_order_parts_count'] = active_items_qs.count()
        ctx['total_on_order_units'] = active_items_qs.aggregate(total=Sum('quantity'))['total'] or 0

        ctx['current_q'] = filters['q']
        ctx['current_status'] = filters['status']
        ctx['current_supplier'] = filters['supplier']
        ctx['suppliers'] = Company.objects.filter(orders__isnull=False).distinct().order_by('name')
        ctx['status_choices'] = Order.STATUS_CHOICES
        return ctx


class OrderDetailView(ArticleContextMixin, DetailView):
    model = Order
    template_name = 'core/order_detail.html'
    context_object_name = 'order'
    article_link_param = 'order'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['items'] = self.object.items.select_related('part', 'part__company', 'part__location').all()
        ctx['item_form'] = OrderItemForm(order=self.object)
        ctx['categories'] = Category.objects.all().order_by('prefix', 'name')
        ctx['locations'] = Location.objects.all().order_by('name')
        ctx['all_parts'] = Part.objects.select_related('company', 'category').all().order_by('part_number')
        return ctx


def order_quick_create_part(request):
    """
    AJAX/POST endpoint to quickly create a new Part while placing or editing an order.
    Supports setting package quantity (the quantity they come in, e.g. box of 50),
    package price, and unit price.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'error': 'POST required'}, status=405)

    name = (request.POST.get('name') or '').strip()
    part_number = (request.POST.get('part_number') or '').strip()
    description = (request.POST.get('description') or '').strip()
    supplier_part_number = (request.POST.get('supplier_part_number') or '').strip()
    category_id = (request.POST.get('category') or '').strip()
    location_id = (request.POST.get('location') or '').strip()
    supplier_id = (request.POST.get('supplier') or '').strip()

    if not name and not description and not part_number:
        return JsonResponse({'status': 'error', 'error': 'Please provide a Part Name or Description.'}, status=400)

    try:
        pkg_qty = int(request.POST.get('package_quantity') or request.POST.get('quantity') or 1)
        if pkg_qty <= 0:
            pkg_qty = 1
    except (ValueError, TypeError):
        pkg_qty = 1

    pkg_price = None
    raw_pkg_price = (request.POST.get('package_price') or request.POST.get('price') or '').strip()
    if raw_pkg_price:
        try:
            pkg_price = Decimal(raw_pkg_price)
        except (InvalidOperation, ValueError):
            pkg_price = None

    u_price = None
    raw_u_price = (request.POST.get('unit_price') or request.POST.get('price_per') or '').strip()
    if raw_u_price:
        try:
            u_price = Decimal(raw_u_price)
        except (InvalidOperation, ValueError):
            u_price = None

    if pkg_price is not None and pkg_qty > 0 and u_price is None:
        u_price = (pkg_price / Decimal(str(pkg_qty))).quantize(Decimal('0.01'))
    elif u_price is not None and pkg_qty > 0 and pkg_price is None:
        pkg_price = (u_price * Decimal(str(pkg_qty))).quantize(Decimal('0.01'))

    category = Category.objects.filter(pk=int(category_id)).first() if category_id.isdigit() else None
    location = Location.objects.filter(pk=int(location_id)).first() if location_id.isdigit() else None
    company = Company.objects.filter(pk=int(supplier_id)).first() if supplier_id.isdigit() else None

    part = Part(
        part_number=part_number,
        name=name or description or part_number,
        description=description or name,
        supplier_part_number=supplier_part_number,
        company=company,
        category=category,
        location=location,
        quantity=pkg_qty,
        price_per=u_price,
        price=pkg_price,
    )
    try:
        part.clean()
        part.save()
    except Exception as exc:
        err_msg = getattr(exc, 'messages', [str(exc)])
        return JsonResponse({'status': 'error', 'error': '; '.join(err_msg)}, status=400)

    return JsonResponse({
        'status': 'ok',
        'part': {
            'id': str(part.pk),
            'part_number': part.part_number,
            'name': part.name or part.description or 'Part',
            'description': part.description or '',
            'quantity': part.quantity or 1,
            'price': f"{part.price:.2f}" if part.price is not None else '',
            'price_per': f"{part.price_per:.2f}" if part.price_per is not None else '0.00',
            'on_hand': part.quantity_on_hand or 0,
            'on_order': part.quantity_on_order or 0,
        }
    })


class OrderCreateView(CreateView):
    """
    Action that allows us to make an order.
    The order has a supplier, expected delivery date, tracking number, and part numbers.
    The part numbers have their on-order number increased by the amount ordered.
    Also allows creating a new part inline and changing the price and package quantity
    (e.g. box of 50) that the part comes in.
    """
    model = Order
    form_class = OrderForm
    template_name = 'core/order_form.html'

    def get_initial(self):
        initial = super().get_initial()
        supplier_id = self.request.GET.get('supplier')
        if supplier_id and supplier_id.isdigit():
            initial['supplier'] = supplier_id
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['all_parts'] = Part.objects.select_related('company', 'category').all().order_by('part_number')
        ctx['categories'] = Category.objects.all().order_by('prefix', 'name')
        ctx['locations'] = Location.objects.all().order_by('name')
        ctx['preselected_part_id'] = self.request.GET.get('part')
        return ctx

    def form_valid(self, form):
        with transaction.atomic():
            order = form.save()

            # Process line items submitted dynamically
            part_ids = self.request.POST.getlist('item_part[]') or self.request.POST.getlist('item_part')
            quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
            package_quantities = (
                self.request.POST.getlist('item_package_quantity[]')
                or self.request.POST.getlist('item_package_quantity')
            )
            package_prices = (
                self.request.POST.getlist('item_package_price[]')
                or self.request.POST.getlist('item_package_price')
            )
            unit_prices = self.request.POST.getlist('item_unit_price[]') or self.request.POST.getlist('item_unit_price')
            notes_list = self.request.POST.getlist('item_notes[]') or self.request.POST.getlist('item_notes')

            # Inline new-part creation fields (when item_part is '__new__' or 'new')
            new_names = self.request.POST.getlist('item_new_name[]') or self.request.POST.getlist('item_new_name')
            new_part_numbers = (
                self.request.POST.getlist('item_new_part_number[]')
                or self.request.POST.getlist('item_new_part_number')
            )
            new_categories = (
                self.request.POST.getlist('item_new_category[]')
                or self.request.POST.getlist('item_new_category')
            )
            new_descriptions = (
                self.request.POST.getlist('item_new_description[]')
                or self.request.POST.getlist('item_new_description')
            )
            new_supplier_pns = (
                self.request.POST.getlist('item_new_supplier_pn[]')
                or self.request.POST.getlist('item_new_supplier_pn')
            )

            items_created = 0
            for i, p_id in enumerate(part_ids):
                p_id_str = str(p_id).strip() if p_id else ''
                if not p_id_str:
                    continue

                try:
                    qty = int(quantities[i]) if i < len(quantities) and str(quantities[i]).strip() else 1
                    if qty <= 0:
                        continue
                except (ValueError, TypeError):
                    qty = 1

                pkg_qty = None
                if i < len(package_quantities) and str(package_quantities[i]).strip():
                    try:
                        parsed_pkg_qty = int(package_quantities[i])
                        if parsed_pkg_qty > 0:
                            pkg_qty = parsed_pkg_qty
                    except (ValueError, TypeError):
                        pkg_qty = None

                pkg_price = None
                if i < len(package_prices) and str(package_prices[i]).strip():
                    try:
                        pkg_price = Decimal(str(package_prices[i]).strip())
                    except (InvalidOperation, ValueError):
                        pkg_price = None

                u_price = None
                if i < len(unit_prices) and str(unit_prices[i]).strip():
                    try:
                        u_price = Decimal(str(unit_prices[i]).strip())
                    except (InvalidOperation, ValueError):
                        u_price = None

                # Compute unit_price from package_price / package_quantity or vice versa
                effective_pkg_qty_for_calc = pkg_qty if (pkg_qty and pkg_qty > 0) else 1
                if pkg_price is not None and u_price is None:
                    u_price = (pkg_price / Decimal(str(effective_pkg_qty_for_calc))).quantize(Decimal('0.01'))
                elif u_price is not None and pkg_price is None and pkg_qty and pkg_qty > 0:
                    pkg_price = (u_price * Decimal(str(pkg_qty))).quantize(Decimal('0.01'))

                item_notes = notes_list[i].strip() if i < len(notes_list) and notes_list[i] else ''

                if p_id_str in ['__new__', 'new']:
                    new_name = new_names[i].strip() if i < len(new_names) and new_names[i] else ''
                    new_pn = new_part_numbers[i].strip() if i < len(new_part_numbers) and new_part_numbers[i] else ''
                    new_cat_id = new_categories[i].strip() if i < len(new_categories) and new_categories[i] else ''
                    new_desc = new_descriptions[i].strip() if i < len(new_descriptions) and new_descriptions[i] else ''
                    new_sku = new_supplier_pns[i].strip() if i < len(new_supplier_pns) and new_supplier_pns[i] else ''

                    if not new_name and not new_desc and not new_pn:
                        continue

                    cat_obj = Category.objects.filter(pk=int(new_cat_id)).first() if new_cat_id.isdigit() else None
                    part = Part.objects.create(
                        part_number=new_pn,
                        name=new_name or new_desc or new_pn,
                        description=new_desc or new_name,
                        supplier_part_number=new_sku,
                        company=order.supplier,
                        category=cat_obj,
                        quantity=pkg_qty if (pkg_qty and pkg_qty > 0) else 1,
                        price_per=u_price,
                        price=pkg_price,
                    )
                elif p_id_str.isdigit():
                    part = get_object_or_404(Part, pk=int(p_id_str))
                    part_updated_fields = []

                    # If package quantity ("quantity that they come in", e.g. box of 50) was set/changed
                    if pkg_qty is not None and pkg_qty > 0 and part.quantity != pkg_qty:
                        part.quantity = pkg_qty
                        part_updated_fields.append('quantity')
                        # Recalculate package price if part already has a price_per
                        if pkg_price is not None:
                            part.price = pkg_price
                            part_updated_fields.append('price')
                        elif part.price_per is not None:
                            part.price = (Decimal(str(part.price_per)) * Decimal(str(pkg_qty))).quantize(Decimal('0.01'))
                            part_updated_fields.append('price')
                    elif pkg_price is not None and part.price != pkg_price:
                        part.price = pkg_price
                        part_updated_fields.append('price')

                    # If pkg_price was explicitly provided without u_price, derive u_price using part.quantity
                    if u_price is None and pkg_price is not None:
                        denom = pkg_qty or part.quantity or 1
                        u_price = (pkg_price / Decimal(str(denom))).quantize(Decimal('0.01'))

                    if u_price is None and part.price_per is not None:
                        u_price = part.price_per

                    if part_updated_fields:
                        part_updated_fields.append('updated_at')
                        part.save(update_fields=part_updated_fields)
                else:
                    continue

                # If part comes in a package (e.g. pkg_qty=50) and the user entered package count (e.g. qty=1 box of 50),
                # convert to total individual units ordered (1 * 50 = 50 units) so inventory & subtotal match $20.20
                effective_pkg_size = pkg_qty if (pkg_qty and pkg_qty > 0) else (part.quantity if (part.quantity and part.quantity > 0) else 1)
                if effective_pkg_size > 1 and qty < effective_pkg_size:
                    total_units_qty = qty * effective_pkg_size
                else:
                    total_units_qty = qty

                OrderItem.objects.create(
                    order=order,
                    part=part,
                    quantity=total_units_qty,
                    unit_price=u_price,
                    notes=item_notes
                )

                # Increase the part's on order number
                part.quantity_on_order = (part.quantity_on_order or 0) + total_units_qty
                part.save(update_fields=['quantity_on_order', 'updated_at'])
                items_created += 1

            _attach_entity_form_document(self.request, order, 'orders', default_type='invoice')

            messages.success(
                self.request,
                f"Order '{order.order_number}' successfully created with {items_created} part item(s)! On-order quantities have been increased."
            )
            return redirect('order_detail', pk=order.pk)


def _cross_tag_article(article, obj):
    """
    Cross-tags an Article to related parent records automatically:
    - Order document/receipt -> also tagged & linked to Order.supplier (Company)
    """
    if isinstance(obj, Order) and obj.supplier_id:
        supplier = obj.supplier
        supplier_tag = Tag.get_or_create_system_tag(supplier)
        article.tags.add(supplier_tag)
        article.companies.add(supplier)


def _attach_entity_form_document(request, obj, m2m_field, default_type='other'):
    """
    Attaches an optional Article/Document dropped or entered on an entity's
    create/edit form (Order, BoM, etc.) using the entity's hidden system tag.
    """
    uploaded_file = request.FILES.get('doc_file')
    external_url = (request.POST.get('doc_external_url') or '').strip()
    title = (request.POST.get('doc_title') or '').strip()
    article_type = (request.POST.get('doc_article_type') or default_type).strip()

    if not uploaded_file and not external_url and not title:
        return None

    if not title:
        title = uploaded_file.name if uploaded_file else external_url[:180]

    sys_tag = Tag.get_or_create_system_tag(obj)
    article = Article.objects.create(
        title=title[:200],
        article_type=article_type,
        file=uploaded_file,
        external_url=external_url,
    )
    article.tags.add(sys_tag)
    getattr(article, m2m_field).add(obj)
    _cross_tag_article(article, obj)
    return article


class OrderUpdateView(UpdateView):
    model = Order
    form_class = OrderForm
    template_name = 'core/order_form.html'

    def dispatch(self, request, *args, **kwargs):
        order = self.get_object()
        if order.is_closed:
            messages.error(
                request,
                f"Order '{order.order_number}' is closed ({order.get_status_display()}) and locked. Closed orders cannot be edited."
            )
            return redirect('order_detail', pk=order.pk)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        old_order = Order.objects.get(pk=self.object.pk)
        order = form.save(commit=False)
        if (
            not old_order.is_closed
            and order.status not in ['RECEIVED', 'CANCELLED']
            and form.has_changed()
        ):
            order.revision = (old_order.revision or 1) + 1
        order.save()
        self.object = order
        _attach_entity_form_document(self.request, order, 'orders', default_type='invoice')
        messages.success(self.request, f"Order '{self.object.order_number}' (Rev {self.object.revision}) was updated.")
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse('order_detail', kwargs={'pk': self.object.pk})


class OrderDeleteView(DeleteView):
    model = Order
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('order_list')

    def dispatch(self, request, *args, **kwargs):
        order = self.get_object()
        if order.is_closed:
            messages.error(
                request,
                f"Order '{order.order_number}' is closed ({order.get_status_display()}) and locked. Closed orders cannot be deleted."
            )
            return redirect('order_detail', pk=order.pk)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            order = self.get_object()
            # Restore on-order quantities for remaining unreceived quantities before deleting
            for item in order.items.select_related('part').all():
                remaining = max(0, item.quantity - item.quantity_received)
                if remaining > 0 and order.status not in ['CANCELLED', 'RECEIVED']:
                    part = item.part
                    part.quantity_on_order = max(0, (part.quantity_on_order or 0) - remaining)
                    part.save(update_fields=['quantity_on_order', 'updated_at'])
            messages.success(self.request, f"Order '{order.order_number}' was deleted and on-order quantities adjusted.")
            return super().form_valid(form)


class OrderItemCreateView(CreateView):
    """
    Adds a line item to an existing order and increments the part's quantity_on_order.
    Supports selecting an existing part OR creating a new part inline, as well as
    changing the price and package quantity (e.g. box of 50).
    """
    model = OrderItem
    form_class = OrderItemForm

    def get_order(self):
        return get_object_or_404(Order, pk=self.kwargs['order_pk'])

    def post(self, request, *args, **kwargs):
        order = self.get_order()
        if order.is_closed:
            messages.error(
                request,
                f"Cannot add items to Order '{order.order_number}' because it is closed ({order.get_status_display()})."
            )
            return redirect('order_detail', pk=order.pk)
        part_val = (request.POST.get('part') or '').strip()

        try:
            qty = int(request.POST.get('quantity') or 1)
            if qty <= 0:
                qty = 1
        except (ValueError, TypeError):
            qty = 1

        pkg_qty = None
        raw_pkg_qty = (request.POST.get('package_quantity') or '').strip()
        if raw_pkg_qty:
            try:
                parsed_pkg = int(raw_pkg_qty)
                if parsed_pkg > 0:
                    pkg_qty = parsed_pkg
            except (ValueError, TypeError):
                pkg_qty = None

        pkg_price = None
        raw_pkg_price = (request.POST.get('package_price') or '').strip()
        if raw_pkg_price:
            try:
                pkg_price = Decimal(raw_pkg_price)
            except (InvalidOperation, ValueError):
                pkg_price = None

        u_price = None
        raw_u_price = (request.POST.get('unit_price') or '').strip()
        if raw_u_price:
            try:
                u_price = Decimal(raw_u_price)
            except (InvalidOperation, ValueError):
                u_price = None

        notes = (request.POST.get('notes') or '').strip()

        with transaction.atomic():
            if part_val in ['__new__', 'new']:
                new_name = (request.POST.get('new_name') or '').strip()
                new_pn = (request.POST.get('new_part_number') or '').strip()
                new_cat_id = (request.POST.get('new_category') or '').strip()
                new_desc = (request.POST.get('new_description') or '').strip()
                new_sku = (request.POST.get('new_supplier_part_number') or '').strip()

                if not new_name and not new_desc and not new_pn:
                    messages.error(request, "Please provide a Part Name or Description for the new part.")
                    return redirect('order_detail', pk=order.pk)

                effective_pkg = pkg_qty if (pkg_qty and pkg_qty > 0) else 1
                if pkg_price is not None and u_price is None:
                    u_price = (pkg_price / Decimal(str(effective_pkg))).quantize(Decimal('0.01'))
                elif u_price is not None and pkg_price is None:
                    pkg_price = (u_price * Decimal(str(effective_pkg))).quantize(Decimal('0.01'))

                cat_obj = Category.objects.filter(pk=int(new_cat_id)).first() if new_cat_id.isdigit() else None
                part = Part.objects.create(
                    part_number=new_pn,
                    name=new_name or new_desc or new_pn,
                    description=new_desc or new_name,
                    supplier_part_number=new_sku,
                    company=order.supplier,
                    category=cat_obj,
                    quantity=effective_pkg,
                    price_per=u_price,
                    price=pkg_price,
                )
            elif part_val.isdigit():
                part = get_object_or_404(Part, pk=int(part_val))
                part_updated_fields = []
                if pkg_qty is not None and pkg_qty > 0 and part.quantity != pkg_qty:
                    part.quantity = pkg_qty
                    part_updated_fields.append('quantity')
                    if part.price_per is not None:
                        part.price = (Decimal(str(part.price_per)) * Decimal(str(pkg_qty))).quantize(Decimal('0.01'))
                        part_updated_fields.append('price')

                effective_pkg = pkg_qty or part.quantity or 1
                if pkg_price is not None and u_price is None:
                    u_price = (pkg_price / Decimal(str(effective_pkg))).quantize(Decimal('0.01'))

                if u_price is None and part.price_per is not None:
                    u_price = part.price_per

                if part_updated_fields:
                    part_updated_fields.append('updated_at')
                    part.save(update_fields=part_updated_fields)
            else:
                messages.error(request, "Please select a valid part or create a new part.")
                return redirect('order_detail', pk=order.pk)

            effective_pkg_size = pkg_qty if (pkg_qty and pkg_qty > 0) else (part.quantity if (part.quantity and part.quantity > 0) else 1)
            if effective_pkg_size > 1 and qty < effective_pkg_size:
                total_units_qty = qty * effective_pkg_size
            else:
                total_units_qty = qty

            item = OrderItem.objects.create(
                order=order,
                part=part,
                quantity=total_units_qty,
                unit_price=u_price,
                notes=notes,
            )
            part.quantity_on_order = (part.quantity_on_order or 0) + item.quantity
            part.save(update_fields=['quantity_on_order', 'updated_at'])
            if not order.is_closed:
                order.revision = (order.revision or 1) + 1
                order.save(update_fields=['revision', 'updated_at'])
            messages.success(
                request,
                f"Added {item.part.part_number} (Qty: {item.quantity}) to Order {order.order_number} (Rev {order.revision}). On-order quantity increased."
            )
            return redirect('order_detail', pk=order.pk)


class OrderItemDeleteView(DeleteView):
    """
    Deletes a line item and decrements the part's quantity_on_order.
    """
    model = OrderItem
    template_name = 'core/confirm_delete.html'

    def dispatch(self, request, *args, **kwargs):
        item = self.get_object()
        if item.order.is_closed:
            messages.error(
                request,
                f"Cannot remove items from Order '{item.order.order_number}' because it is closed ({item.order.get_status_display()})."
            )
            return redirect('order_detail', pk=item.order.pk)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        item = self.get_object()
        order = item.order
        with transaction.atomic():
            remaining = max(0, item.quantity - item.quantity_received)
            if remaining > 0 and order.status not in ['CANCELLED', 'RECEIVED']:
                part = item.part
                part.quantity_on_order = max(0, (part.quantity_on_order or 0) - remaining)
                part.save(update_fields=['quantity_on_order', 'updated_at'])
            if not order.is_closed:
                order.revision = (order.revision or 1) + 1
                order.save(update_fields=['revision', 'updated_at'])
            messages.success(
                self.request,
                f"Removed {item.part.part_number} from order (Rev {order.revision}). On-order quantity adjusted."
            )
            return super().form_valid(form)

    def get_success_url(self):
        return reverse('order_detail', kwargs={'pk': self.object.order.pk})


def order_receive_item(request, order_pk, item_pk):
    """
    Action to receive units for a specific order line item.
    Increases on_hand, decreases on_order, and updates the Part's price model
    (price_per, price, and package quantity if provided) to the ordered/received price.
    """
    if request.method != 'POST':
        return redirect('order_detail', pk=order_pk)

    order = get_object_or_404(Order, pk=order_pk)
    item = get_object_or_404(OrderItem, pk=item_pk, order=order)

    try:
        qty_to_receive = int(request.POST.get('quantity_received', item.remaining_to_receive))
    except (ValueError, TypeError):
        qty_to_receive = item.remaining_to_receive

    if qty_to_receive <= 0:
        messages.warning(request, "Receive quantity must be at least 1.")
        return redirect('order_detail', pk=order_pk)

    qty_to_receive = min(qty_to_receive, item.remaining_to_receive)

    with transaction.atomic():
        part = item.part

        # Check if package quantity ("quantity that they come in", e.g. box of 50) was provided/updated
        raw_pkg_qty = (request.POST.get('package_quantity') or '').strip()
        if raw_pkg_qty:
            try:
                parsed_pkg_qty = int(raw_pkg_qty)
                if parsed_pkg_qty > 0:
                    part.quantity = parsed_pkg_qty
            except (ValueError, TypeError):
                pass

        # Check if unit_price or package_price was provided/overridden during receipt, else use item.unit_price
        raw_unit_price = (request.POST.get('unit_price') or '').strip()
        raw_pkg_price = (request.POST.get('package_price') or '').strip()

        received_pkg_price = None
        if raw_pkg_price:
            try:
                received_pkg_price = Decimal(raw_pkg_price)
            except (InvalidOperation, ValueError):
                received_pkg_price = None

        received_unit_price = None
        if raw_unit_price:
            try:
                received_unit_price = Decimal(raw_unit_price)
            except (InvalidOperation, ValueError):
                received_unit_price = None

        if received_unit_price is None and received_pkg_price is not None:
            denom = part.quantity if (part.quantity and part.quantity > 0) else 1
            received_unit_price = (received_pkg_price / Decimal(str(denom))).quantize(Decimal('0.01'))

        if received_unit_price is not None:
            item.unit_price = received_unit_price
        else:
            received_unit_price = item.unit_price

        item.quantity_received += qty_to_receive
        item.save(update_fields=['quantity_received', 'unit_price', 'updated_at'])

        # Decrease on order, increase on hand
        part.quantity_on_order = max(0, (part.quantity_on_order or 0) - qty_to_receive)
        part.quantity_on_hand = (part.quantity_on_hand or 0) + qty_to_receive
        part.quantity_availible = max(0, part.quantity_on_hand - (part.quantity_committed or 0))

        # Update the price in the Part model when ordered at a price and received
        part_update_fields = ['quantity_on_order', 'quantity_on_hand', 'quantity_availible', 'quantity', 'updated_at']
        if received_unit_price is not None:
            old_price_per = part.price_per
            part.price_per = received_unit_price
            if received_pkg_price is not None:
                part.price = received_pkg_price
            elif part.price is not None and old_price_per == received_unit_price:
                pass
            elif part.quantity and part.quantity > 0:
                part.price = (received_unit_price * Decimal(str(part.quantity))).quantize(Decimal('0.01'))
            else:
                part.price = received_unit_price
            part_update_fields.extend(['price_per', 'price'])

        part.save(update_fields=part_update_fields)

        # Update order status
        if order.is_fully_received:
            order.status = 'RECEIVED'
        else:
            order.status = 'PARTIALLY_RECEIVED'
        order.save(update_fields=['status', 'updated_at'])

        price_msg = f" Price updated to ${part.price_per:.2f}/unit." if received_unit_price is not None else ""
        messages.success(
            request,
            f"Received {qty_to_receive} units of {part.part_number}! On-hand is now {part.quantity_on_hand}, On-order is {part.quantity_on_order}.{price_msg}"
        )

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('order_detail', pk=order_pk)


def _receive_all_items_for_order(order):
    """
    Receives all remaining unreceived items on the given Order.
    Returns (items_received_count, total_units_received).
    """
    items_received_count = 0
    total_units_received = 0

    for item in order.items.select_related('part').all():
        remaining = item.remaining_to_receive
        if remaining <= 0:
            continue

        part = item.part
        item.quantity_received += remaining
        item.save(update_fields=['quantity_received', 'updated_at'])

        part.quantity_on_order = max(0, (part.quantity_on_order or 0) - remaining)
        part.quantity_on_hand = (part.quantity_on_hand or 0) + remaining
        part.quantity_availible = max(0, part.quantity_on_hand - (part.quantity_committed or 0))

        part_update_fields = ['quantity_on_order', 'quantity_on_hand', 'quantity_availible', 'updated_at']
        if item.unit_price is not None:
            old_price_per = part.price_per
            part.price_per = item.unit_price
            if part.price is not None and old_price_per == item.unit_price:
                pass
            elif part.quantity and part.quantity > 0:
                part.price = (item.unit_price * Decimal(str(part.quantity))).quantize(Decimal('0.01'))
            else:
                part.price = item.unit_price
            part_update_fields.extend(['price_per', 'price'])

        part.save(update_fields=part_update_fields)
        items_received_count += 1
        total_units_received += remaining

    if order.items.exists():
        order.status = 'RECEIVED'
        order.save(update_fields=['status', 'updated_at'])

    return items_received_count, total_units_received


def order_receive_all(request, pk):
    """
    Action to receive all remaining items on a specific Purchase Order at once.
    """
    if request.method != 'POST':
        return redirect('order_detail', pk=pk)

    order = get_object_or_404(Order, pk=pk)
    with transaction.atomic():
        items_count, units_count = _receive_all_items_for_order(order)

    if units_count > 0:
        messages.success(
            request,
            f"Received all remaining items on Order {order.order_number} ({items_count} line item(s), {units_count} total units)! Inventory on-hand and part prices updated."
        )
    else:
        messages.info(request, f"Order {order.order_number} has no remaining unreceived items.")

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('order_detail', pk=order.pk)


def orders_receive_everything(request):
    """
    Action to receive everything currently on order across all active Purchase Orders
    (and any standalone on-order quantities on parts).
    """
    if request.method != 'POST':
        return redirect('order_receive_action')

    orders_updated = 0
    total_items = 0
    total_units = 0

    with transaction.atomic():
        active_orders = Order.objects.filter(
            status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED']
        ).prefetch_related('items__part')

        for order in active_orders:
            i_count, u_count = _receive_all_items_for_order(order)
            if u_count > 0:
                orders_updated += 1
                total_items += i_count
                total_units += u_count

        # Also handle any parts that had standalone quantity_on_order > 0 not tied to an active Order
        standalone_parts = Part.objects.filter(quantity_on_order__gt=0)
        for part in standalone_parts:
            rem = part.quantity_on_order
            part.quantity_on_hand = (part.quantity_on_hand or 0) + rem
            part.quantity_on_order = 0
            part.quantity_availible = max(0, part.quantity_on_hand - (part.quantity_committed or 0))
            part.save(update_fields=['quantity_on_hand', 'quantity_on_order', 'quantity_availible', 'updated_at'])
            total_units += rem
            total_items += 1

    if total_units > 0:
        messages.success(
            request,
            f"Received everything on order! Processed {orders_updated} purchase order(s) and moved {total_units} total unit(s) across {total_items} item(s) into on-hand inventory."
        )
    else:
        messages.info(request, "There are currently no outstanding items on order to receive.")

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('order_receive_action')


class OrderReceiveActionView(TemplateView):
    """
    Dedicated 'Receive Orders' action center where users can see all pending/open orders
    and unreceived line items, and either receive individual items, receive an entire PO,
    or receive everything that was on order with one click.
    """
    template_name = 'core/order_receive_action.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        active_orders = list(
            Order.objects.filter(status__in=['PENDING', 'ORDERED', 'PARTIALLY_RECEIVED'])
            .select_related('supplier')
            .prefetch_related('items__part', 'items__part__location', 'items__part__category')
            .order_by('expected_delivery_date', '-order_date')
        )

        orders_with_pending = []
        total_pending_units = 0
        total_pending_items = 0

        for order in active_orders:
            pending_items = [item for item in order.items.all() if item.remaining_to_receive > 0]
            if pending_items:
                order.pending_items = pending_items
                order.pending_units = sum(item.remaining_to_receive for item in pending_items)
                orders_with_pending.append(order)
                total_pending_units += order.pending_units
                total_pending_items += len(pending_items)

        ctx['active_orders'] = orders_with_pending
        ctx['total_pending_orders'] = len(orders_with_pending)
        ctx['total_pending_items'] = total_pending_items
        ctx['total_pending_units'] = total_pending_units
        ctx['recently_received_orders'] = (
            Order.objects.filter(status='RECEIVED')
            .select_related('supplier')
            .order_by('-updated_at')[:5]
        )
        return ctx


# ==============================================================================
# KIT ACTION & BUILD ACTION VIEWS
# ==============================================================================

def _execute_bom_kit(bom, kits_count=1):
    """
    Moves all components for `kits_count` units of `bom` into a kit by increasing
    each part's `quantity_committed` and updating `quantity_availible`.
    Returns (components_count, total_units_kitted, shortages_list).
    """
    items = list(bom.items.select_related('part').all())
    shortages = []
    for item in items:
        part = item.part
        req_qty = item.quantity * kits_count
        on_hand = part.quantity_on_hand or 0
        committed = part.quantity_committed or 0
        uncommitted = max(0, on_hand - committed)
        if uncommitted < req_qty:
            shortages.append(f"{part.part_number} (need {req_qty}, uncommitted available {uncommitted})")

    total_units_kitted = 0
    for item in items:
        part = item.part
        req_qty = item.quantity * kits_count
        part.quantity_committed = (part.quantity_committed or 0) + req_qty
        part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
        part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
        total_units_kitted += req_qty

    return len(items), total_units_kitted, shortages


def bom_kit_action(request, pk):
    """
    POST action to move everything from a BoM into a Kit (increases committed quantity).
    """
    if request.method != 'POST':
        return redirect('bom_detail', pk=pk)

    bom = get_object_or_404(BOM, pk=pk)
    try:
        kits_count = int(request.POST.get('quantity', 1))
        if kits_count <= 0:
            kits_count = 1
    except (ValueError, TypeError):
        kits_count = 1

    if not bom.items.exists():
        messages.warning(request, f"BOM '{bom.name}' has no components to kit.")
        return redirect('bom_detail', pk=bom.pk)

    with transaction.atomic():
        sheet_fields = []
        if 'build_sheet_url' in request.POST:
            new_build_sheet = (request.POST.get('build_sheet_url') or '').strip()
            if new_build_sheet != (bom.build_sheet_url or ''):
                bom.build_sheet_url = new_build_sheet
                sheet_fields.append('build_sheet_url')
        if 'inspection_sheet_url' in request.POST:
            new_inspection_sheet = (request.POST.get('inspection_sheet_url') or '').strip()
            if new_inspection_sheet != (bom.inspection_sheet_url or ''):
                bom.inspection_sheet_url = new_inspection_sheet
                sheet_fields.append('inspection_sheet_url')
        if sheet_fields:
            sheet_fields.append('updated_at')
            bom.save(update_fields=sheet_fields)

        comp_count, total_kitted, shortages = _execute_bom_kit(bom, kits_count=kits_count)

    msg = (
        f"Moved {kits_count} kit(s) of '{bom.name}' ({comp_count} unique component(s), "
        f"{total_kitted} total parts) to Committed Kit inventory!"
    )
    if shortages:
        messages.warning(
            request,
            f"{msg} Note: Shortages detected on {', '.join(shortages)}."
        )
    else:
        messages.success(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('bom_detail', pk=bom.pk)


def _execute_bom_build(bom, build_count=1, consume_committed=True, assembly_number=None, sale_price=None):
    """
    Takes all required parts for `build_count` units of `bom` out of inventory AND adds the
    built assembly (`build_count` units) to `bom.quantity_on_hand`, assigning a 1000-series
    `assembly_number` if not already set (or if overridden by `assembly_number`):
    - Decreases each component `part.quantity_on_hand` by required quantity (floored at 0)
    - If `consume_committed` is True, also decreases `part.quantity_committed` up to the required quantity
    - Recalculates `part.quantity_availible`
    - Assigns 1000-series `bom.assembly_number` and increases `bom.quantity_on_hand` by `build_count`
    Returns (components_count, total_units_consumed, shortages_list).
    """
    items = list(bom.items.select_related('part').all())
    shortages = []
    for item in items:
        part = item.part
        req_qty = item.quantity * build_count
        on_hand = part.quantity_on_hand or 0
        if on_hand < req_qty:
            shortages.append(f"{part.part_number} (need {req_qty}, on hand {on_hand})")

    total_consumed = 0
    for item in items:
        part = item.part
        req_qty = item.quantity * build_count
        old_on_hand = part.quantity_on_hand or 0
        old_committed = part.quantity_committed or 0

        part.quantity_on_hand = max(0, old_on_hand - req_qty)
        if consume_committed and old_committed > 0:
            part.quantity_committed = max(0, old_committed - min(old_committed, req_qty))
        part.quantity_availible = max(0, part.quantity_on_hand - (part.quantity_committed or 0))
        part.save(update_fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible', 'updated_at'])
        total_consumed += req_qty

    # Assign 1000-series assembly number and add built assembly units to finished inventory
    bom_update_fields = ['quantity_on_hand', 'updated_at']
    if assembly_number and str(assembly_number).strip():
        desired_asm_num = str(assembly_number).strip()
        # Only set if not conflicting with another BOM
        if not BOM.objects.filter(assembly_number=desired_asm_num).exclude(pk=bom.pk).exists():
            bom.assembly_number = desired_asm_num
            bom_update_fields.append('assembly_number')

    if not bom.assembly_number:
        bom.assembly_number = BOM.generate_next_assembly_number(exclude_pk=bom.pk)
        if 'assembly_number' not in bom_update_fields:
            bom_update_fields.append('assembly_number')

    if sale_price is not None and str(sale_price).strip() != '':
        try:
            bom.sale_price = Decimal(str(sale_price).strip())
            bom_update_fields.append('sale_price')
        except (InvalidOperation, ValueError):
            pass

    bom.quantity_on_hand = (bom.quantity_on_hand or 0) + build_count
    bom.save(update_fields=bom_update_fields)
    try:
        bom.sync_part()
    except Exception:
        pass

    return len(items), total_consumed, shortages


def bom_build_action(request, pk):
    """
    POST action to build an assembly from a BoM, taking all required parts out of inventory,
    assigning a 1000-series assembly number, and adding the built assembly to inventory.
    """
    if request.method != 'POST':
        return redirect('bom_detail', pk=pk)

    bom = get_object_or_404(BOM, pk=pk)
    try:
        build_count = int(request.POST.get('quantity', 1))
        if build_count <= 0:
            build_count = 1
    except (ValueError, TypeError):
        build_count = 1

    consume_committed = request.POST.get('consume_committed', '1') != '0'
    assembly_number = request.POST.get('assembly_number')
    sale_price = request.POST.get('sale_price')

    if not bom.items.exists():
        messages.warning(request, f"BOM '{bom.name}' has no components to build.")
        return redirect('bom_detail', pk=bom.pk)

    with transaction.atomic():
        comp_count, total_consumed, shortages = _execute_bom_build(
            bom,
            build_count=build_count,
            consume_committed=consume_committed,
            assembly_number=assembly_number,
            sale_price=sale_price,
        )

    msg = (
        f"Built {build_count} unit(s) of Assembly {bom.assembly_number} — '{bom.name}'! "
        f"Removed {total_consumed} component(s) from parts inventory and added {build_count} built assembly unit(s) "
        f"(Assemblies On-Hand: {bom.quantity_on_hand})."
    )
    if shortages:
        messages.warning(
            request,
            f"{msg} Note: Insufficient on-hand stock for {', '.join(shortages)} (floored at 0)."
        )
    else:
        messages.success(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('bom_detail', pk=bom.pk)


def bom_close_kit_action(request, pk):
    """
    POST action to close/complete a Kit for a BoM (consumes the committed kit parts out of
    inventory and adds the built 1000-series assembly to inventory, or if action_type == 'return'
    returns them to uncommitted available stock).
    """
    if request.method != 'POST':
        return redirect('bom_detail', pk=pk)

    bom = get_object_or_404(BOM, pk=pk)
    try:
        kits_count = int(request.POST.get('quantity', 1))
        if kits_count <= 0:
            kits_count = 1
    except (ValueError, TypeError):
        kits_count = 1

    action_type = request.POST.get('action_type', 'build').strip().lower()
    assembly_number = request.POST.get('assembly_number')
    sale_price = request.POST.get('sale_price')

    if not bom.items.exists():
        messages.warning(request, f"BOM '{bom.name}' has no components.")
        return redirect('bom_detail', pk=bom.pk)

    with transaction.atomic():
        if action_type == 'return':
            items = list(bom.items.select_related('part').all())
            total_returned = 0
            for item in items:
                part = item.part
                req_qty = item.quantity * kits_count
                old_committed = part.quantity_committed or 0
                released = min(old_committed, req_qty)
                part.quantity_committed = max(0, old_committed - released)
                part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                total_returned += released
            messages.success(
                request,
                f"Closed {kits_count} kit(s) of '{bom.name}' and returned {total_returned} committed part(s) back to available stock."
            )
        else:
            comp_count, total_consumed, shortages = _execute_bom_build(
                bom,
                build_count=kits_count,
                consume_committed=True,
                assembly_number=assembly_number,
                sale_price=sale_price,
            )
            msg = (
                f"Closed {kits_count} kit(s) into Assembly {bom.assembly_number} — '{bom.name}'! "
                f"Picked {total_consumed} committed part(s) out of inventory and added {kits_count} built assembly unit(s) "
                f"(Assemblies On-Hand: {bom.quantity_on_hand})."
            )
            if shortages:
                messages.warning(request, f"{msg} Note: Shortages on {', '.join(shortages)}.")
            else:
                messages.success(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('bom_detail', pk=bom.pk)


def _compute_bom_kit_metrics(bom):
    """
    Computes `max_kits`, `kitted_sets`, `max_builds`, and `total_committed_parts` for a BoM.
    """
    items = list(bom.items.all())
    if items:
        bom.max_kits = min(
            max(0, (i.part.quantity_on_hand or 0) - (i.part.quantity_committed or 0)) // max(1, i.quantity)
            for i in items
        )
        bom.kitted_sets = min(
            (i.part.quantity_committed or 0) // max(1, i.quantity)
            for i in items
        )
        bom.max_builds = min(
            max(0, i.part.quantity_on_hand or 0) // max(1, i.quantity)
            for i in items
        )
        bom.total_committed_parts = sum((i.part.quantity_committed or 0) for i in items)
    else:
        bom.max_kits = 0
        bom.kitted_sets = 0
        bom.max_builds = 0
        bom.total_committed_parts = 0
    return bom


def bom_adjust_kit_action(request, pk):
    """
    POST action to adjust a BoM's kit quantity:
    - mode='add': add `quantity` kits (commits components)
    - mode='subtract' / 'return': subtract `quantity` kits and return components to available stock
    - mode='set': set kitted sets to exact target `target_kits` (adds or returns the difference)
    - mode='delete' / 'clear': delete/clear all kitted sets for this BoM and return committed parts to stock
    - mode='build' / 'close': close & build `quantity` (or all) kitted sets, deducting from on-hand and committed
    """
    if request.method != 'POST':
        return redirect('kit_action')

    bom = get_object_or_404(BOM.objects.prefetch_related('items__part'), pk=pk)
    next_url = request.POST.get('next') or reverse('kit_action')

    if not bom.items.exists():
        messages.warning(request, f"BOM '{bom.name}' has no components.")
        return redirect(next_url)

    _compute_bom_kit_metrics(bom)
    current_kits = bom.kitted_sets
    mode = (request.POST.get('mode') or 'set').strip().lower()

    try:
        qty = int(request.POST.get('quantity', 1))
    except (ValueError, TypeError):
        qty = 1

    try:
        target_kits = int(request.POST.get('target_kits', current_kits))
        if target_kits < 0:
            target_kits = 0
    except (ValueError, TypeError):
        target_kits = current_kits

    if mode == 'add':
        qty = max(1, qty)
        with transaction.atomic():
            comp_count, total_kitted, shortages = _execute_bom_kit(bom, kits_count=qty)
        msg = f"Added {qty} kit(s) of '{bom.name}' ({total_kitted} total component parts committed)."
        if shortages:
            messages.warning(request, f"{msg} Note: Shortages on {', '.join(shortages)}.")
        else:
            messages.success(request, msg)
        return redirect(next_url)

    elif mode in ('subtract', 'return'):
        qty = max(1, qty)
        with transaction.atomic():
            items = list(bom.items.select_related('part').all())
            total_returned = 0
            for item in items:
                part = item.part
                req_qty = item.quantity * qty
                old_committed = part.quantity_committed or 0
                released = min(old_committed, req_qty)
                if released > 0:
                    part.quantity_committed = max(0, old_committed - released)
                    part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                    part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                    total_returned += released
        messages.success(
            request,
            f"Subtracted {qty} kit(s) from '{bom.name}' and returned {total_returned} committed part(s) to available stock."
        )
        return redirect(next_url)

    elif mode in ('delete', 'clear'):
        kits_to_clear = max(1, current_kits)
        with transaction.atomic():
            items = list(bom.items.select_related('part').all())
            total_returned = 0
            for item in items:
                part = item.part
                old_committed = part.quantity_committed or 0
                req_qty = item.quantity * kits_to_clear
                released = min(old_committed, req_qty) if current_kits > 0 else old_committed
                if released > 0:
                    part.quantity_committed = max(0, old_committed - released)
                    part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                    part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                    total_returned += released
        messages.success(
            request,
            f"Deleted active kit(s) for '{bom.name}' and returned {total_returned} committed part(s) back to available inventory."
        )
        return redirect(next_url)

    elif mode in ('build', 'close'):
        kits_to_build = max(1, qty if 'quantity' in request.POST else current_kits)
        assembly_number = request.POST.get('assembly_number')
        sale_price = request.POST.get('sale_price')
        with transaction.atomic():
            comp_count, total_consumed, shortages = _execute_bom_build(
                bom,
                build_count=kits_to_build,
                consume_committed=True,
                assembly_number=assembly_number,
                sale_price=sale_price,
            )
        msg = (
            f"Closed & built {kits_to_build} kit(s) into Assembly {bom.assembly_number} — '{bom.name}' "
            f"({total_consumed} parts deducted from inventory, {kits_to_build} assembly unit(s) added; "
            f"Assemblies On-Hand: {bom.quantity_on_hand})."
        )
        if shortages:
            messages.warning(request, f"{msg} Note: Shortages on {', '.join(shortages)}.")
        else:
            messages.success(request, msg)
        return redirect(next_url)

    else:
        # mode == 'set': adjust from current_kits to target_kits
        delta = target_kits - current_kits
        if delta > 0:
            with transaction.atomic():
                comp_count, total_kitted, shortages = _execute_bom_kit(bom, kits_count=delta)
            msg = f"Adjusted '{bom.name}' kits from {current_kits} to {target_kits} (+{delta} kit(s), {total_kitted} parts committed)."
            if shortages:
                messages.warning(request, f"{msg} Note: Shortages on {', '.join(shortages)}.")
            else:
                messages.success(request, msg)
        elif delta < 0:
            remove_kits = abs(delta)
            with transaction.atomic():
                items = list(bom.items.select_related('part').all())
                total_returned = 0
                for item in items:
                    part = item.part
                    req_qty = item.quantity * remove_kits
                    old_committed = part.quantity_committed or 0
                    released = min(old_committed, req_qty)
                    if released > 0:
                        part.quantity_committed = max(0, old_committed - released)
                        part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                        part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                        total_returned += released
            messages.success(
                request,
                f"Adjusted '{bom.name}' kits from {current_kits} to {target_kits} (-{remove_kits} kit(s), {total_returned} parts returned to stock)."
            )
        else:
            # Even when target_kits == current_kits, ensure any newly added component
            # whose quantity_committed is below (item.quantity * target_kits) gets synced up
            synced_units = 0
            if target_kits > 0:
                with transaction.atomic():
                    for item in bom.items.select_related('part').all():
                        part = item.part
                        expected_c = (item.quantity or 1) * target_kits
                        old_c = part.quantity_committed or 0
                        if old_c < expected_c:
                            diff_c = expected_c - old_c
                            part.quantity_committed = expected_c
                            part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                            synced_units += diff_c
            if synced_units > 0:
                messages.success(
                    request,
                    f"Synced '{bom.name}' to {target_kits} kit(s) and committed {synced_units} missing component unit(s)."
                )
            else:
                messages.info(request, f"Kit quantity for '{bom.name}' is already {target_kits}.")
        return redirect(next_url)


def part_adjust_committed_action(request, pk):
    """
    POST action to directly adjust, add, subtract, or clear/delete a specific Part's
    `quantity_committed` (kitted quantity), or consume it from on-hand inventory.
    """
    if request.method != 'POST':
        return redirect('kit_action')

    part = get_object_or_404(Part, pk=pk)
    next_url = request.POST.get('next') or reverse('kit_action')
    mode = (request.POST.get('mode') or 'set').strip().lower()
    old_committed = part.quantity_committed or 0
    old_on_hand = part.quantity_on_hand or 0

    try:
        qty = int(request.POST.get('quantity', 1))
    except (ValueError, TypeError):
        qty = 1

    try:
        target_committed = int(request.POST.get('target_committed', old_committed))
        if target_committed < 0:
            target_committed = 0
    except (ValueError, TypeError):
        target_committed = old_committed

    with transaction.atomic():
        if mode == 'add':
            qty = max(1, qty)
            part.quantity_committed = old_committed + qty
            part.quantity_availible = max(0, old_on_hand - part.quantity_committed)
            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            messages.success(
                request,
                f"Added {qty} to committed kit count for {part.part_number} (Committed: {old_committed} → {part.quantity_committed})."
            )
        elif mode in ('subtract', 'return'):
            qty = max(1, qty)
            part.quantity_committed = max(0, old_committed - qty)
            part.quantity_availible = max(0, old_on_hand - part.quantity_committed)
            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            messages.success(
                request,
                f"Returned {min(old_committed, qty)} committed unit(s) of {part.part_number} to available stock (Committed: {old_committed} → {part.quantity_committed})."
            )
        elif mode in ('delete', 'clear'):
            part.quantity_committed = 0
            part.quantity_availible = max(0, old_on_hand)
            part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            messages.success(
                request,
                f"Cleared committed kit allocation for {part.part_number} ({old_committed} unit(s) returned to available stock)."
            )
        elif mode in ('consume', 'build', 'pick'):
            consume_qty = max(1, qty if 'quantity' in request.POST else old_committed)
            part.quantity_on_hand = max(0, old_on_hand - consume_qty)
            part.quantity_committed = max(0, old_committed - consume_qty)
            part.quantity_availible = max(0, part.quantity_on_hand - part.quantity_committed)
            part.save(update_fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible', 'updated_at'])
            messages.success(
                request,
                f"Picked {consume_qty} kitted unit(s) of {part.part_number} from inventory (On-Hand: {old_on_hand} → {part.quantity_on_hand}, Committed: {old_committed} → {part.quantity_committed})."
            )
        else:
            # mode == 'set'
            if target_committed != old_committed:
                part.quantity_committed = target_committed
                part.quantity_availible = max(0, old_on_hand - part.quantity_committed)
                part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                messages.success(
                    request,
                    f"Updated committed kit quantity for {part.part_number}: {old_committed} → {part.quantity_committed}."
                )
            else:
                messages.info(request, f"Committed quantity for {part.part_number} is already {old_committed}.")

    return redirect(next_url)


class KitActionView(TemplateView):
    """
    Dedicated 'Kits Management & Pick/Adjust Kits' page where users can:
    - View all active Kits and all BoM Assemblies with their kitted counts
    - Add (+), subtract (-), set exact kit quantities, close/build kits, or delete/uncommit kits
    - View and directly adjust, add, subtract, or clear every individual kitted/committed component part
    """
    template_name = 'core/kit_action.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        boms = list(BOM.objects.prefetch_related('items__part', 'items__part__location', 'documents').order_by('name'))
        active_kits_count = 0
        total_kitted_sets = 0
        for bom in boms:
            _compute_bom_kit_metrics(bom)
            if bom.kitted_sets > 0:
                active_kits_count += 1
                total_kitted_sets += bom.kitted_sets

        committed_parts = list(
            Part.objects.filter(quantity_committed__gt=0)
            .select_related('category', 'location', 'company')
            .prefetch_related('bom_items__bom')
            .order_by('part_number')
        )
        total_committed_units = sum((p.quantity_committed or 0) for p in committed_parts)

        ctx['boms'] = boms
        ctx['active_kits'] = [b for b in boms if b.kitted_sets > 0 or b.total_committed_parts > 0]
        ctx['active_kits_count'] = active_kits_count
        ctx['total_kitted_sets'] = total_kitted_sets
        ctx['total_built_assemblies'] = sum((b.quantity_on_hand or 0) for b in boms)
        ctx['next_assembly_number'] = BOM.generate_next_assembly_number()
        ctx['committed_parts'] = committed_parts
        ctx['committed_parts_count'] = len(committed_parts)
        ctx['total_committed_units'] = total_committed_units
        ctx['all_parts'] = Part.objects.select_related('category', 'location').order_by('part_number')

        selected_id = self.request.GET.get('bom')
        selected_bom = None
        if selected_id and str(selected_id).isdigit():
            selected_bom = next((b for b in boms if b.pk == int(selected_id)), None)
        if not selected_bom and boms:
            selected_bom = boms[0]
        ctx['selected_bom'] = selected_bom
        if ctx['selected_bom']:
            ctx['selected_bom_documents'] = list(ctx['selected_bom'].documents.all())
        else:
            ctx['selected_bom_documents'] = []
        ctx['document_form'] = BOMDocumentForm()
        return ctx

    def post(self, request, *args, **kwargs):
        action = (request.POST.get('action') or '').strip()
        if action == 'update_sheets':
            bom_id = request.POST.get('bom')
            if bom_id and str(bom_id).isdigit():
                bom = get_object_or_404(BOM, pk=int(bom_id))
                bom.build_sheet_url = (request.POST.get('build_sheet_url') or '').strip()
                bom.inspection_sheet_url = (request.POST.get('inspection_sheet_url') or '').strip()
                bom.save(update_fields=['build_sheet_url', 'inspection_sheet_url', 'updated_at'])
                messages.success(request, f"Updated Build Sheet & Inspection Sheet links for '{bom.name}'.")
                return redirect(f"{reverse('kit_action')}?bom={bom.pk}#pullSheetSection")
            messages.error(request, "Please select a valid BoM to update sheets.")
            return redirect('kit_action')

        if action == 'adjust_part':
            part_id = request.POST.get('part_id')
            if part_id and str(part_id).isdigit():
                return part_adjust_committed_action(request, pk=int(part_id))
            messages.error(request, "Please select a valid component part to adjust.")
            return redirect('kit_action')

        if action == 'adjust_bom':
            bom_id = request.POST.get('bom')
            if bom_id and str(bom_id).isdigit():
                return bom_adjust_kit_action(request, pk=int(bom_id))
            messages.error(request, "Please select a valid Bill of Materials (BoM) to adjust.")
            return redirect('kit_action')

        bom_id = request.POST.get('bom')
        if not bom_id or not str(bom_id).isdigit():
            messages.error(request, "Please select a valid Bill of Materials (BoM) to kit.")
            return redirect('kit_action')
        if request.POST.get('close_kit') == '1':
            return bom_close_kit_action(request, pk=int(bom_id))
        return bom_kit_action(request, pk=int(bom_id))


class BuildActionView(TemplateView):
    """
    Dedicated 'Build Assembly' action page where users select a BoM Assembly, specify build
    quantity, and deduct all required parts from on-hand (and committed kit) inventory.
    """
    template_name = 'core/build_action.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        boms = list(BOM.objects.prefetch_related('items__part', 'items__part__location', 'documents').order_by('name'))
        for bom in boms:
            items = list(bom.items.all())
            if items:
                bom.max_builds = min(
                    max(0, i.part.quantity_on_hand or 0) // max(1, i.quantity)
                    for i in items
                )
                bom.kitted_sets = min(
                    (i.part.quantity_committed or 0) // max(1, i.quantity)
                    for i in items
                )
            else:
                bom.max_builds = 0
                bom.kitted_sets = 0
        ctx['boms'] = boms
        ctx['total_built_assemblies'] = sum((b.quantity_on_hand or 0) for b in boms)
        ctx['next_assembly_number'] = BOM.generate_next_assembly_number()
        selected_id = self.request.GET.get('bom')
        if selected_id and selected_id.isdigit():
            ctx['selected_bom'] = next((b for b in boms if b.pk == int(selected_id)), None)
        if boms:
            ctx['selected_bom'] = boms[0]
        else:
            ctx['selected_bom'] = None
        if ctx['selected_bom']:
            ctx['selected_bom_documents'] = list(ctx['selected_bom'].documents.all())
        else:
            ctx['selected_bom_documents'] = []
        ctx['document_form'] = BOMDocumentForm()
        return ctx

    def post(self, request, *args, **kwargs):
        bom_id = request.POST.get('bom')
        if not bom_id or not str(bom_id).isdigit():
            messages.error(request, "Please select a valid Bill of Materials (BoM) to build.")
            return redirect('build_action')
        return bom_build_action(request, pk=int(bom_id))


# ==============================================================================
# TAKE INVENTORY SHEET (INTERACTIVE ADJUSTMENTS)
# ==============================================================================

class TakeInventoryView(TemplateView):
    """
    Interactive Take Inventory Sheet that shows what should be there (System On-Hand,
    Committed, Available, On-Order, Storage Location) grouped by Category and allows
    auditors to enter actual physical counts and commit inventory adjustments.
    """
    template_name = 'core/take_inventory.html'

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('take_inventory_filters', None)
            return redirect('take_inventory')
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'take_inventory_filters', COUNT_SHEET_FILTER_KEYS)
        qs = get_count_sheet_queryset(self.request, session_key='take_inventory_filters')
        parts_list = _attach_kit_allocations(qs)

        category_map = {}
        for part in parts_list:
            cat = part.category
            cat_id = cat.pk if cat else 'none'
            if cat_id not in category_map:
                category_map[cat_id] = {
                    'category': cat,
                    'category_name': cat.name if cat else 'Uncategorized / General Components',
                    'prefix': cat.get_prefix() if cat else '',
                    'parts': [],
                    'total_on_hand': 0,
                    'total_items': 0,
                }
            category_map[cat_id]['parts'].append(part)
            category_map[cat_id]['total_on_hand'] += (part.quantity_on_hand or 0)
            category_map[cat_id]['total_items'] += 1

        groups = list(category_map.values())
        groups.sort(key=lambda g: (len(g['prefix']), g['prefix'], g['category_name']))
        ctx['groups'] = groups
        ctx['total_parts'] = qs.count()
        ctx['total_categories'] = len(groups)
        ctx['total_on_hand'] = sum(g['total_on_hand'] for g in groups)
        ctx['categories'] = Category.get_hierarchical_categories()
        ctx['locations'] = Location.objects.all().order_by('name')
        ctx['current_category'] = filters['category']
        ctx['current_location'] = filters['location']
        ctx['current_stock'] = filters['stock']
        ctx['current_q'] = filters['q']
        ctx['generated_at'] = timezone.now()
        return ctx

    def post(self, request, *args, **kwargs):
        adjusted_parts = 0
        net_delta = 0

        # Support both array inputs (part_id[] / actual_count[]) and named inputs (actual_count_<pk>)
        part_ids = request.POST.getlist('part_id[]') or request.POST.getlist('part_id')
        actual_counts = request.POST.getlist('actual_count[]') or request.POST.getlist('actual_count')

        updates_map = {}
        if part_ids and actual_counts:
            for i, pid in enumerate(part_ids):
                if str(pid).isdigit() and i < len(actual_counts):
                    raw_val = str(actual_counts[i]).strip()
                    if raw_val != '':
                        try:
                            updates_map[int(pid)] = int(raw_val)
                        except (ValueError, TypeError):
                            pass

        for key, val in request.POST.items():
            if key.startswith('actual_count_'):
                pid_str = key.replace('actual_count_', '').strip()
                raw_val = str(val).strip()
                if pid_str.isdigit() and raw_val != '':
                    try:
                        updates_map[int(pid_str)] = int(raw_val)
                    except (ValueError, TypeError):
                        pass

        parts_to_adjust = []
        missing_reasons = []

        if updates_map:
            parts = Part.objects.filter(pk__in=updates_map.keys())
            for part in parts:
                new_on_hand = max(0, updates_map[part.pk])
                old_on_hand = part.quantity_on_hand or 0
                if new_on_hand != old_on_hand:
                    delta = new_on_hand - old_on_hand
                    reason = (
                        request.POST.get(f'reason_{part.pk}')
                        or request.POST.get(f'adjustment_reason_{part.pk}')
                        or request.POST.get('adjustment_reason')
                        or ''
                    ).strip()
                    if not reason:
                        missing_reasons.append(f"{part.part_number} ({old_on_hand} → {new_on_hand})")
                    else:
                        parts_to_adjust.append((part, old_on_hand, new_on_hand, delta, reason))

        if missing_reasons:
            messages.error(
                request,
                f"A reason must be included for every inventory adjustment! Missing reason for: {', '.join(missing_reasons)}"
            )
            return redirect('take_inventory')

        if parts_to_adjust:
            with transaction.atomic():
                for part, old_on_hand, new_on_hand, delta, reason in parts_to_adjust:
                    part.quantity_on_hand = new_on_hand
                    part.quantity_availible = max(0, new_on_hand - (part.quantity_committed or 0))
                    part.save(update_fields=['quantity_on_hand', 'quantity_availible', 'updated_at'])
                    if hasattr(part, 'assembly_bom') and part.assembly_bom:
                        part.assembly_bom.quantity_on_hand = new_on_hand
                        part.assembly_bom.save(update_fields=['quantity_on_hand', 'updated_at'])

                    InventoryAdjustment.objects.create(
                        part=part,
                        old_quantity=old_on_hand,
                        new_quantity=new_on_hand,
                        delta=delta,
                        reason=reason,
                        user=request.user if request.user.is_authenticated else None,
                    )
                    adjusted_parts += 1
                    net_delta += delta

        if adjusted_parts > 0:
            sign = f"+{net_delta}" if net_delta > 0 else str(net_delta)
            messages.success(
                request,
                f"Inventory adjustment applied! Updated on-hand quantities for {adjusted_parts} part(s) (Net change: {sign} units)."
            )
        else:
            messages.info(request, "No inventory discrepancies or changes were detected to adjust.")

        return redirect('take_inventory')


# ==============================================================================
# 900-SERIES ASSEMBLY STOCK ADJUSTMENT & SALES / INVOICES VIEWS
# ==============================================================================

def bom_adjust_assembly_stock(request, pk):
    """
    POST action to directly adjust a 1000-series Assembly's `quantity_on_hand`,
    `assembly_number`, or `sale_price` (supports mode='add', 'subtract', 'set').
    """
    if request.method != 'POST':
        return redirect('bom_detail', pk=pk)

    bom = get_object_or_404(BOM, pk=pk)
    next_url = request.POST.get('next') or reverse('bom_detail', kwargs={'pk': bom.pk})
    mode = (request.POST.get('mode') or 'set').strip().lower()
    old_on_hand = bom.quantity_on_hand or 0

    try:
        qty = int(request.POST.get('quantity', 1))
    except (ValueError, TypeError):
        qty = 1

    try:
        target_on_hand = int(request.POST.get('target_on_hand', old_on_hand))
        if target_on_hand < 0:
            target_on_hand = 0
    except (ValueError, TypeError):
        target_on_hand = old_on_hand

    update_fields = ['updated_at']

    raw_asm_num = request.POST.get('assembly_number')
    if raw_asm_num is not None and str(raw_asm_num).strip():
        desired_asm_num = str(raw_asm_num).strip()
        if desired_asm_num != bom.assembly_number:
            if BOM.objects.filter(assembly_number=desired_asm_num).exclude(pk=bom.pk).exists():
                messages.error(request, f"Assembly number '{desired_asm_num}' is already assigned to another assembly.")
                return redirect(next_url)
            bom.assembly_number = desired_asm_num
            update_fields.append('assembly_number')
    elif not bom.assembly_number:
        bom.assembly_number = BOM.generate_next_assembly_number(exclude_pk=bom.pk)
        update_fields.append('assembly_number')

    raw_sale_price = request.POST.get('sale_price')
    if raw_sale_price is not None:
        raw_sp_str = str(raw_sale_price).strip()
        if raw_sp_str == '':
            bom.sale_price = None
            update_fields.append('sale_price')
        else:
            try:
                bom.sale_price = Decimal(raw_sp_str)
                update_fields.append('sale_price')
            except (InvalidOperation, ValueError):
                pass

    if mode == 'add':
        qty = max(1, qty)
        bom.quantity_on_hand = old_on_hand + qty
        update_fields.append('quantity_on_hand')
        bom.save(update_fields=update_fields)
        messages.success(
            request,
            f"Added {qty} built assembly unit(s) to {bom.assembly_number} — '{bom.name}' (On-Hand: {old_on_hand} → {bom.quantity_on_hand})."
        )
    elif mode == 'subtract':
        qty = max(1, qty)
        bom.quantity_on_hand = max(0, old_on_hand - qty)
        update_fields.append('quantity_on_hand')
        bom.save(update_fields=update_fields)
        messages.success(
            request,
            f"Removed {min(old_on_hand, qty)} built assembly unit(s) from {bom.assembly_number} — '{bom.name}' (On-Hand: {old_on_hand} → {bom.quantity_on_hand})."
        )
    else:
        if 'target_on_hand' in request.POST:
            bom.quantity_on_hand = target_on_hand
            update_fields.append('quantity_on_hand')
        bom.save(update_fields=update_fields)
        messages.success(
            request,
            f"Updated Assembly {bom.assembly_number} — '{bom.name}' (Built On-Hand: {bom.quantity_on_hand})."
        )

    try:
        part = bom.sync_part()
        if part and bom.quantity_on_hand != old_on_hand:
            delta = bom.quantity_on_hand - old_on_hand
            reason = (request.POST.get('reason') or f"Built assembly {mode} adjustment for {bom.assembly_number}").strip()
            InventoryAdjustment.objects.create(
                part=part,
                old_quantity=old_on_hand,
                new_quantity=bom.quantity_on_hand,
                delta=delta,
                reason=reason,
                user=request.user if request.user.is_authenticated else None,
            )
    except Exception:
        pass

    return redirect(next_url)


SALE_FILTER_KEYS = ['q', 'status', 'payment_method']


def _get_allowed_serial_options(extra_serials=None):
    """
    Returns (options_list, allowed_set) of serial numbers from existing Kits and Assemblies.
    Only serial numbers present on existing Kits or Assemblies (or blank) are allowed on Quotes/Invoices.
    """
    seen = {}
    for asm in Assembly.objects.exclude(serial_number='').order_by('serial_number', 'assembly_number'):
        sn = (asm.serial_number or '').strip()
        if sn and sn not in seen:
            seen[sn] = f"{sn} ({asm.assembly_number} — {asm.name})"
    for kit in Kit.objects.exclude(serial_number='').select_related('bom').order_by('serial_number', 'kit_number'):
        sn = (kit.serial_number or '').strip()
        if sn and sn not in seen:
            seen[sn] = f"{sn} ({kit.kit_number} — {kit.bom.name})"
    if extra_serials:
        for sn in extra_serials:
            clean = (sn or '').strip()
            if clean and clean not in seen:
                seen[clean] = clean
    options = [{'value': sn, 'label': label} for sn, label in sorted(seen.items(), key=lambda kv: kv[0].lower())]
    return options, set(seen.keys())


def _get_company_logo_file_uri():
    logo_file = (Path(settings.BASE_DIR) / 'static' / 'images' / 'logo.jpeg').resolve()
    return f"file://{logo_file}" if logo_file.exists() else ''


def generate_and_save_invoice_pdf(sale, request=None):
    """
    Renders and saves the WeasyPrint PDF for an AssemblySale invoice into MEDIA_ROOT/invoices/.
    Returns (rel_path, pdf_bytes).
    """
    import weasyprint

    context = {
        'sale': sale,
        'items': list(sale.items.all()),
        'company_name': AssemblySale.DEFAULT_COMPANY_NAME,
        'company_address': AssemblySale.DEFAULT_COMPANY_ADDRESS,
        'company_phone': AssemblySale.DEFAULT_COMPANY_PHONE,
        'company_email': AssemblySale.DEFAULT_COMPANY_EMAIL,
        'logo_path': _get_company_logo_file_uri(),
        'generated_at': timezone.now(),
        'request': request,
    }

    base_url = request.build_absolute_uri('/') if request else f"file://{settings.BASE_DIR}/"
    html_content = render_to_string('core/invoice_pdf.html', context)
    pdf_bytes = weasyprint.HTML(
        string=html_content,
        base_url=base_url
    ).write_pdf()

    invoices_dir = Path(settings.MEDIA_ROOT) / 'invoices'
    invoices_dir.mkdir(parents=True, exist_ok=True)
    filename = f"Invoice_{sale.invoice_number}.pdf"
    file_path = invoices_dir / filename
    with open(file_path, 'wb') as f:
        f.write(pdf_bytes)

    rel_path = f"invoices/{filename}"
    if sale.pdf_file.name != rel_path:
        sale.pdf_file.name = rel_path
        sale.save(update_fields=['pdf_file', 'updated_at'])

    return rel_path, pdf_bytes


def _deduct_sale_item_stock(item):
    """
    Deducts built stock for a paid/close-out invoice line item directly from
    the Assembly (BOM.quantity_on_hand) and marks matching built unit(s) SOLD.
    """
    qty = item.quantity or 1
    bom_obj = item.bom
    if not bom_obj and item.item_number:
        bom_obj = BOM.objects.filter(assembly_number=item.item_number).first()
    if not bom_obj:
        return None

    bom_obj.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed'])
    old_oh = bom_obj.quantity_on_hand or 0
    shortage = f"{bom_obj.assembly_number} (needed {qty}, had {old_oh} built)" if old_oh < qty else None

    remaining_qty = qty
    if item.serial_number:
        asm = Assembly.objects.filter(serial_number=item.serial_number, status='BUILT').first()
        if asm:
            asm.status = 'SOLD'
            asm.save()
            remaining_qty = max(0, remaining_qty - 1)
    if remaining_qty > 0:
        bom_obj.refresh_from_db(fields=['quantity_on_hand'])
        new_oh = max(0, (bom_obj.quantity_on_hand or 0) - remaining_qty)
        BOM.objects.filter(pk=bom_obj.pk).update(quantity_on_hand=new_oh)
        built_ids = list(
            Assembly.objects.filter(bom=bom_obj, status='BUILT')
            .order_by('id')
            .values_list('id', flat=True)[:remaining_qty]
        )
        if built_ids:
            Assembly.objects.filter(pk__in=built_ids).update(status='SOLD')
    return shortage


def _restore_sale_item_stock(item):
    """Restores built stock to the Assembly (BOM.quantity_on_hand) when a paid invoice is reopened or deleted."""
    qty = item.quantity or 1
    bom_obj = item.bom
    if not bom_obj and item.item_number:
        bom_obj = BOM.objects.filter(assembly_number=item.item_number).first()
    if not bom_obj:
        return

    remaining_qty = qty
    if item.serial_number:
        asm = Assembly.objects.filter(serial_number=item.serial_number, status='SOLD').first()
        if asm:
            asm.status = 'BUILT'
            asm.save()
            remaining_qty = max(0, remaining_qty - 1)
    if remaining_qty > 0:
        bom_obj.refresh_from_db(fields=['quantity_on_hand'])
        new_oh = (bom_obj.quantity_on_hand or 0) + remaining_qty
        BOM.objects.filter(pk=bom_obj.pk).update(quantity_on_hand=new_oh)
        sold_ids = list(
            Assembly.objects.filter(bom=bom_obj, status='SOLD')
            .order_by('-id')
            .values_list('id', flat=True)[:remaining_qty]
        )
        if sold_ids:
            Assembly.objects.filter(pk__in=sold_ids).update(status='BUILT')


def _get_quotable_assembly_parts():
    """Returns all active (non-archived) 930/940/950 Assembly Parts with their active BoM attached."""
    parts = list(
        Part.objects.select_related('category')
        .prefetch_related('target_boms')
        .filter(is_archived=False)
        .filter(
            Q(category__prefix__startswith='93') |
            Q(category__prefix__startswith='94') |
            Q(category__prefix__startswith='95')
        )
        .order_by('part_number')
    )
    for p in parts:
        boms = [b for b in p.target_boms.all() if not b.is_archived]
        p.active_bom = boms[0] if boms else None
    return parts


class AssemblySaleListView(ListView):
    """
    Lists all 930+ Assemblies and the history of all Sales / Invoices with
    sequential invoice numbers, shipping details, payment terms, and Outstanding / Due / Late filters.
    """
    model = AssemblySale
    template_name = 'core/sale_list.html'
    context_object_name = 'sales'
    paginate_by = 25

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('sale_list_filters', None)
            return redirect('sale_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'sale_list_filters', SALE_FILTER_KEYS)
        qs = AssemblySale.objects.prefetch_related('items', 'items__bom', 'items__part').all()
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(invoice_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(customer_email__icontains=q) |
                Q(customer_phone__icontains=q) |
                Q(tracking_number__icontains=q) |
                Q(items__item_number__icontains=q) |
                Q(items__description__icontains=q)
            ).distinct()
        status_filter = filters['status']
        if status_filter:
            qs = qs.filter(status=status_filter)
        payment_method = filters['payment_method']
        if payment_method:
            qs = qs.filter(payment_method=payment_method)
        qs = qs.order_by('-invoice_date', '-created_at')

        aging = (self.request.GET.get('aging') or '').strip().lower()
        if aging in ('outstanding', 'due', 'late', 'paid'):
            all_list = list(qs)
            if aging == 'outstanding':
                return [s for s in all_list if s.is_outstanding]
            if aging == 'due':
                return [s for s in all_list if s.is_due]
            if aging == 'late':
                return [s for s in all_list if s.is_late]
            if aging == 'paid':
                return [s for s in all_list if s.is_paid]
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'sale_list_filters', SALE_FILTER_KEYS)
        boms = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name'))
        for bom in boms:
            _compute_bom_kit_metrics(bom)
        ctx['assemblies'] = boms
        ctx['assembly_parts'] = _get_quotable_assembly_parts()
        ctx['built_assemblies'] = list(
            Assembly.objects.filter(status='BUILT', is_archived=False)
            .select_related('category', 'bom', 'kit')
            .order_by('assembly_number')
        )
        ctx['built_assemblies_count'] = sum(1 for b in boms if (b.quantity_on_hand or 0) > 0)
        ctx['total_built_units'] = sum((b.quantity_on_hand or 0) for b in boms)

        all_sales = list(AssemblySale.objects.prefetch_related('items').all())
        ctx['total_invoices_count'] = len(all_sales)
        ctx['unpaid_invoices_count'] = sum(1 for s in all_sales if s.is_outstanding)
        ctx['paid_invoices_count'] = sum(1 for s in all_sales if s.is_paid)
        ctx['outstanding_total'] = sum((s.total_amount for s in all_sales if s.is_outstanding), Decimal('0.00'))
        ctx['due_invoices_count'] = sum(1 for s in all_sales if s.is_due)
        ctx['due_total'] = sum((s.total_amount for s in all_sales if s.is_due), Decimal('0.00'))
        ctx['late_invoices_count'] = sum(1 for s in all_sales if s.is_late)
        ctx['late_total'] = sum((s.total_amount for s in all_sales if s.is_late), Decimal('0.00'))
        ctx['total_revenue'] = sum((s.total_amount for s in all_sales if s.is_paid), Decimal('0.00'))
        ctx['total_invoiced_amount'] = sum((s.total_amount for s in all_sales), Decimal('0.00'))
        ctx['total_units_sold'] = sum(s.total_quantity for s in all_sales if s.is_paid)

        ctx['current_q'] = filters['q']
        ctx['current_status'] = filters['status']
        ctx['current_payment_method'] = filters['payment_method']
        ctx['current_aging'] = (self.request.GET.get('aging') or '').strip().lower()
        ctx['status_choices'] = AssemblySale.STATUS_CHOICES
        ctx['payment_method_choices'] = AssemblySale.PAYMENT_METHOD_CHOICES
        ctx['next_invoice_number'] = AssemblySale.generate_next_invoice_number()
        return ctx


class AssemblySaleCreateView(CreateView):
    """
    Page to create an invoice for 1000-series assemblies (built or not built yet).
    If status='UNPAID', the invoice is created without deducting assembly inventory yet.
    When the assembly is built and payment received, closing the invoice marks it PAID,
    stamps it with a big PAID stamp, and deducts the assembly from stock.
    Saves the print-ready PDF to media/invoices/.
    """
    model = AssemblySale
    form_class = AssemblySaleForm
    template_name = 'core/sale_form.html'

    def get_initial(self):
        initial = super().get_initial()
        initial['invoice_number'] = AssemblySale.generate_next_invoice_number()
        initial['invoice_date'] = timezone.now().date()
        initial['status'] = 'UNPAID'
        initial['payment_date'] = None
        initial['customer_name'] = AssemblySale.DEFAULT_COMPANY_NAME
        initial['customer_address'] = AssemblySale.DEFAULT_COMPANY_ADDRESS
        initial['customer_phone'] = AssemblySale.DEFAULT_COMPANY_PHONE
        initial['customer_email'] = AssemblySale.DEFAULT_COMPANY_EMAIL
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        boms = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name'))
        built_assemblies = list(
            Assembly.objects.filter(status='BUILT', is_archived=False)
            .select_related('category', 'bom')
            .order_by('assembly_number')
        )
        ctx['assemblies'] = boms
        ctx['assembly_parts'] = _get_quotable_assembly_parts()
        ctx['built_assemblies'] = built_assemblies
        ctx['customers'] = Customer.objects.order_by('name')
        ctx['allowed_serial_options'], _ = _get_allowed_serial_options()
        ctx['next_invoice_number'] = AssemblySale.generate_next_invoice_number()
        preselected_part_id = self.request.GET.get('part')
        if preselected_part_id and preselected_part_id.isdigit():
            ctx['preselected_part'] = next((p for p in ctx['assembly_parts'] if p.pk == int(preselected_part_id)), None)
        else:
            ctx['preselected_part'] = None
        preselected_bom_id = self.request.GET.get('bom')
        if preselected_bom_id and preselected_bom_id.isdigit():
            ctx['preselected_bom'] = next((b for b in boms if b.pk == int(preselected_bom_id)), None)
        else:
            ctx['preselected_bom'] = None
        preselected_asm_id = self.request.GET.get('assembly')
        if preselected_asm_id and preselected_asm_id.isdigit():
            ctx['preselected_assembly'] = next((a for a in built_assemblies if a.pk == int(preselected_asm_id)), None)
        else:
            ctx['preselected_assembly'] = None
        return ctx

    def form_valid(self, form):
        bom_ids = self.request.POST.getlist('item_bom[]') or self.request.POST.getlist('item_bom')
        item_numbers = self.request.POST.getlist('item_number[]') or self.request.POST.getlist('item_number')
        serial_numbers = self.request.POST.getlist('item_serial_number[]') or self.request.POST.getlist('item_serial_number')
        descriptions = self.request.POST.getlist('item_description[]') or self.request.POST.getlist('item_description')
        quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
        unit_prices = self.request.POST.getlist('item_unit_price[]') or self.request.POST.getlist('item_unit_price')

        _, allowed_serials = _get_allowed_serial_options()
        row_count = max(len(bom_ids), len(item_numbers), len(descriptions))
        parsed_rows = []
        for i in range(row_count):
            b_id_str = str(bom_ids[i]).strip() if i < len(bom_ids) and bom_ids[i] else ''
            i_num = str(item_numbers[i]).strip() if i < len(item_numbers) and item_numbers[i] else ''
            i_serial = str(serial_numbers[i]).strip() if i < len(serial_numbers) and serial_numbers[i] else ''
            i_desc = str(descriptions[i]).strip() if i < len(descriptions) and descriptions[i] else ''

            if i_serial and i_serial not in allowed_serials:
                messages.error(self.request, f"Serial number '{i_serial}' does not exist on any Kit or Assembly. Please choose an existing serial number or leave it blank.")
                return self.form_invalid(form)

            bom_obj = None
            if b_id_str.isdigit():
                bom_obj = BOM.objects.filter(pk=int(b_id_str)).first()

            if not bom_obj and not i_num and not i_desc:
                continue

            try:
                qty = int(quantities[i]) if i < len(quantities) and str(quantities[i]).strip() else 1
                if qty <= 0:
                    continue
            except (ValueError, TypeError):
                qty = 1

            u_price = None
            if i < len(unit_prices) and str(unit_prices[i]).strip():
                try:
                    u_price = Decimal(str(unit_prices[i]).strip())
                except (InvalidOperation, ValueError):
                    u_price = None

            if bom_obj:
                if not i_num:
                    i_num = bom_obj.assembly_number or BOM.generate_next_assembly_number(exclude_pk=bom_obj.pk)
                if not i_desc:
                    i_desc = f"{bom_obj.name}" + (f" — {bom_obj.description}" if bom_obj.description else "")
                if u_price is None:
                    u_price = bom_obj.sell_price_for_quote

            if u_price is None:
                u_price = Decimal('0.00')

            parsed_rows.append({
                'bom': bom_obj,
                'item_number': i_num or '900-001',
                'serial_number': i_serial,
                'description': i_desc or 'Built Assembly',
                'quantity': qty,
                'unit_price': u_price,
            })

        if not parsed_rows:
            messages.error(self.request, "Please select at least one Assembly or enter an item to invoice.")
            return self.form_invalid(form)

        status_val = form.cleaned_data.get('status') or self.request.POST.get('status') or 'UNPAID'
        is_closeout = bool(form.cleaned_data.get('is_closeout'))
        if is_closeout:
            status_val = 'PAID'
        is_paid = (status_val == 'PAID') or is_closeout

        with transaction.atomic():
            sale = form.save(commit=False)
            sale.status = status_val
            sale.stock_deducted = is_paid
            if is_paid and not sale.payment_date and not is_closeout:
                sale.payment_date = timezone.now().date()
            elif not is_paid and not form.cleaned_data.get('payment_date'):
                sale.payment_date = None
            sale.save()
            self.object = sale

            shortages = []
            total_units = 0
            for row in parsed_rows:
                bom_obj = row['bom']
                qty = row['quantity']
                sale_item = AssemblySaleItem.objects.create(
                    sale=sale,
                    bom=bom_obj,
                    item_number=row['item_number'],
                    serial_number=row['serial_number'],
                    description=row['description'],
                    quantity=qty,
                    unit_price=row['unit_price'],
                )
                total_units += qty

                if is_paid:
                    sh = _deduct_sale_item_stock(sale_item)
                    if sh:
                        shortages.append(sh)

            # Generate and save the PDF file to disk in media/invoices/
            generate_and_save_invoice_pdf(sale, request=self.request)

            if is_paid:
                msg = (
                    f"Invoice {sale.invoice_number} created and marked PAID! "
                    f"Deducted {total_units} assembly unit(s) from built stock. PDF invoice saved to media/invoices/."
                )
                if shortages:
                    messages.warning(self.request, f"{msg} Note: Low built stock for {', '.join(shortages)}.")
                else:
                    messages.success(self.request, msg)
            else:
                messages.success(
                    self.request,
                    f"Invoice {sale.invoice_number} created (Status: Unpaid / Assembly not built yet)! "
                    f"Assemblies have not been deducted from built stock yet. PDF invoice saved to media/invoices/."
                )

        return redirect('sale_detail', pk=sale.pk)


class AssemblySaleDetailView(ArticleContextMixin, DetailView):
    """
    Displays the printable / PDF-ready Invoice for an `AssemblySale` with PAID STAMP overlay
    when paid, action button to Mark Paid & Close, and action to email the invoice PDF.
    """
    model = AssemblySale
    template_name = 'core/sale_detail.html'
    context_object_name = 'sale'
    article_link_param = 'sale'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        items = list(self.object.items.select_related('bom').all())
        ctx['items'] = items
        ctx['company_name'] = AssemblySale.DEFAULT_COMPANY_NAME
        ctx['company_address'] = AssemblySale.DEFAULT_COMPANY_ADDRESS
        ctx['company_phone'] = AssemblySale.DEFAULT_COMPANY_PHONE
        ctx['company_email'] = AssemblySale.DEFAULT_COMPANY_EMAIL
        ctx['can_fulfill'] = all(
            (item.bom.quantity_on_hand or 0) >= item.quantity
            for item in items if item.bom
        )
        return ctx


class ReceiptListView(ListView):
    """
    Lists all Paid & Closed Customer Invoices as Official Payment Receipts.
    """
    model = AssemblySale
    template_name = 'core/receipt_list.html'
    context_object_name = 'receipts'
    paginate_by = 25

    def get_queryset(self):
        qs = AssemblySale.objects.filter(status='PAID').prefetch_related('items', 'items__bom')
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(invoice_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(customer_email__icontains=q) |
                Q(customer_phone__icontains=q) |
                Q(items__item_number__icontains=q) |
                Q(items__description__icontains=q)
            ).distinct()
        payment_method = (self.request.GET.get('payment_method') or '').strip()
        if payment_method:
            qs = qs.filter(payment_method=payment_method)
        return qs.order_by('-payment_date', '-invoice_date', '-id')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        all_paid = list(AssemblySale.objects.filter(status='PAID').prefetch_related('items'))
        ctx['total_receipts_count'] = len(all_paid)
        ctx['total_received_amount'] = sum((s.total_amount for s in all_paid), Decimal('0.00'))
        ctx['total_units_sold'] = sum(s.total_quantity for s in all_paid)
        ctx['unpaid_invoices_count'] = AssemblySale.objects.filter(status='UNPAID').count()
        ctx['current_q'] = (self.request.GET.get('q') or '').strip()
        ctx['current_payment_method'] = (self.request.GET.get('payment_method') or '').strip()
        ctx['payment_method_choices'] = AssemblySale.PAYMENT_METHOD_CHOICES
        return ctx


class ReceiptDetailView(ArticleContextMixin, DetailView):
    """
    Official Customer Payment Receipt view for a Paid & Closed AssemblySale.
    """
    model = AssemblySale
    template_name = 'core/receipt_detail.html'
    context_object_name = 'sale'
    article_link_param = 'sale'

    def get_queryset(self):
        return AssemblySale.objects.filter(status='PAID').prefetch_related('items', 'items__bom')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['items'] = list(self.object.items.select_related('bom').all())
        ctx['company_name'] = AssemblySale.DEFAULT_COMPANY_NAME
        ctx['company_address'] = AssemblySale.DEFAULT_COMPANY_ADDRESS
        ctx['company_phone'] = AssemblySale.DEFAULT_COMPANY_PHONE
        ctx['company_email'] = AssemblySale.DEFAULT_COMPANY_EMAIL
        return ctx


class AssemblySaleUpdateView(UpdateView):
    """
    Allows editing invoice header details (customer info, payment method, payment date, notes, status)
    and line items on an existing `AssemblySale`, synchronizing built stock deduction and PDF.
    """
    model = AssemblySale
    form_class = AssemblySaleForm
    template_name = 'core/sale_form.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['assemblies'] = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name'))
        ctx['assembly_parts'] = _get_quotable_assembly_parts()
        ctx['built_assemblies'] = list(
            Assembly.objects.filter(status='BUILT', is_archived=False)
            .select_related('category', 'bom')
            .order_by('assembly_number')
        )
        ctx['customers'] = Customer.objects.order_by('name')
        existing_items = list(self.object.items.select_related('bom').all())
        ctx['existing_items'] = existing_items
        ctx['allowed_serial_options'], _ = _get_allowed_serial_options(
            extra_serials=[it.serial_number for it in existing_items if it.serial_number]
        )
        return ctx

    def form_valid(self, form):
        with transaction.atomic():
            old_sale = AssemblySale.objects.get(pk=self.object.pk)
            old_status = old_sale.status
            old_revision = old_sale.revision or 1
            old_stock_deducted = old_sale.stock_deducted
            old_items_snapshot = [
                (item.bom_id, item.item_number, item.serial_number, item.description, item.quantity, item.unit_price)
                for item in old_sale.items.all()
            ]
            items_changed = False

            # Validate serial numbers before mutating
            if 'item_number[]' in self.request.POST or 'item_bom[]' in self.request.POST:
                serial_numbers = self.request.POST.getlist('item_serial_number[]') or self.request.POST.getlist('item_serial_number')
                _, allowed_serials = _get_allowed_serial_options(
                    extra_serials=[it.serial_number for it in old_sale.items.all() if it.serial_number]
                )
                for sn in serial_numbers:
                    clean_sn = (sn or '').strip()
                    if clean_sn and clean_sn not in allowed_serials:
                        messages.error(self.request, f"Serial number '{clean_sn}' does not exist on any Kit or Assembly. Please choose an existing serial number or leave it blank.")
                        return self.form_invalid(form)

            sale = form.save()
            self.object = sale
            new_status = sale.status
            should_deduct = (new_status == 'PAID')

            # If line items were submitted in the update form, sync them
            if 'item_number[]' in self.request.POST or 'item_bom[]' in self.request.POST:
                bom_ids = self.request.POST.getlist('item_bom[]') or self.request.POST.getlist('item_bom')
                item_numbers = self.request.POST.getlist('item_number[]') or self.request.POST.getlist('item_number')
                serial_numbers = self.request.POST.getlist('item_serial_number[]') or self.request.POST.getlist('item_serial_number')
                descriptions = self.request.POST.getlist('item_description[]') or self.request.POST.getlist('item_description')
                quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
                unit_prices = self.request.POST.getlist('item_unit_price[]') or self.request.POST.getlist('item_unit_price')

                row_count = max(len(bom_ids), len(item_numbers), len(descriptions))
                new_rows = []
                for i in range(row_count):
                    b_id_str = str(bom_ids[i]).strip() if i < len(bom_ids) and bom_ids[i] else ''
                    i_num = str(item_numbers[i]).strip() if i < len(item_numbers) and item_numbers[i] else ''
                    i_serial = str(serial_numbers[i]).strip() if i < len(serial_numbers) and serial_numbers[i] else ''
                    i_desc = str(descriptions[i]).strip() if i < len(descriptions) and descriptions[i] else ''
                    bom_obj = BOM.objects.filter(pk=int(b_id_str)).first() if b_id_str.isdigit() else None
                    if not bom_obj and not i_num and not i_desc:
                        continue
                    try:
                        qty = max(1, int(quantities[i])) if i < len(quantities) and str(quantities[i]).strip() else 1
                    except (ValueError, TypeError):
                        qty = 1
                    try:
                        u_price = Decimal(str(unit_prices[i]).strip()) if i < len(unit_prices) and str(unit_prices[i]).strip() else Decimal('0.00')
                    except (InvalidOperation, ValueError):
                        u_price = Decimal('0.00')
                    new_rows.append({
                        'bom': bom_obj,
                        'item_number': i_num or (bom_obj.assembly_number if bom_obj else '900-001'),
                        'serial_number': i_serial,
                        'description': i_desc or (bom_obj.name if bom_obj else 'Assembly'),
                        'quantity': qty,
                        'unit_price': u_price,
                    })

                if new_rows:
                    new_items_snapshot = [
                        (row['bom'].pk if row['bom'] else None, row['item_number'], row['serial_number'], row['description'], row['quantity'], row['unit_price'])
                        for row in new_rows
                    ]
                    items_changed = (old_items_snapshot != new_items_snapshot)

                    # If stock was previously deducted, restore old quantities first
                    if old_stock_deducted:
                        for old_item in sale.items.select_related('bom', 'part').all():
                            _restore_sale_item_stock(old_item)

                    sale.items.all().delete()
                    for row in new_rows:
                        created_item = AssemblySaleItem.objects.create(
                            sale=sale,
                            bom=row['bom'],
                            item_number=row['item_number'],
                            serial_number=row['serial_number'],
                            description=row['description'],
                            quantity=row['quantity'],
                            unit_price=row['unit_price'],
                        )
                        if should_deduct:
                            _deduct_sale_item_stock(created_item)

                    sale.stock_deducted = should_deduct
            else:
                # Line items unchanged, check status transition
                if should_deduct and not old_stock_deducted:
                    for item in sale.items.select_related('bom', 'part').all():
                        _deduct_sale_item_stock(item)
                    sale.stock_deducted = True
                elif not should_deduct and old_stock_deducted:
                    for item in sale.items.select_related('bom', 'part').all():
                        _restore_sale_item_stock(item)
                    sale.stock_deducted = False

            if should_deduct and not sale.payment_date and not sale.is_closeout:
                sale.payment_date = timezone.now().date()

            if old_status != 'PAID' and new_status != 'PAID' and (form.has_changed() or items_changed):
                sale.revision = old_revision + 1

            sale.save(update_fields=['status', 'stock_deducted', 'payment_date', 'revision', 'updated_at'])

            # Synchronize 900-series inventory parts
            for item in sale.items.select_related('bom').all():
                if item.bom:
                    try:
                        item.bom.sync_part()
                    except Exception:
                        pass

            # Regenerate saved PDF
            generate_and_save_invoice_pdf(sale, request=self.request)

            messages.success(self.request, f"Invoice {sale.invoice_number} (Rev {sale.revision}) updated successfully and PDF refreshed!")
            return redirect('sale_detail', pk=sale.pk)


def sale_mark_paid(request, pk):
    """
    POST action to close an invoice and mark it as PAID:
    - Deducts the assemblies from built inventory (bom.quantity_on_hand)
    - Sets `stock_deducted = True` and `status = 'PAID'`
    - Sets `payment_date = today` if not set
    - Regenerates and saves the updated PDF with the big "PAID" stamp
    """
    if request.method != 'POST':
        return redirect('sale_detail', pk=pk)

    sale = get_object_or_404(AssemblySale.objects.prefetch_related('items', 'items__bom'), pk=pk)
    shortages = []

    with transaction.atomic():
        if not sale.stock_deducted:
            for item in sale.items.select_related('bom', 'part').all():
                sh = _deduct_sale_item_stock(item)
                if sh:
                    shortages.append(sh)
            sale.stock_deducted = True

        sale.status = 'PAID'
        if not sale.payment_date:
            sale.payment_date = timezone.now().date()
        sale.save(update_fields=['status', 'stock_deducted', 'payment_date', 'updated_at'])

        # Regenerate saved PDF with the big PAID stamp
        generate_and_save_invoice_pdf(sale, request=request)

    msg = f"Invoice {sale.invoice_number} is now marked as PAID & Closed! Assemblies were deducted from built stock, and the stamped PDF was saved to disk."
    if shortages:
        messages.warning(request, f"{msg} Note: Low built stock for {', '.join(shortages)}.")
    else:
        messages.success(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('sale_detail', pk=sale.pk)


def sale_send_email(request, pk):
    """
    POST action to send the invoice PDF via email to the customer.
    Uses default from email michael@granarywatch.com.
    """
    if request.method != 'POST':
        return redirect('sale_detail', pk=pk)

    sale = get_object_or_404(AssemblySale.objects.prefetch_related('items', 'items__bom'), pk=pk)
    recipient = (request.POST.get('recipient') or sale.customer_email or AssemblySale.DEFAULT_COMPANY_EMAIL).strip()
    subject = (request.POST.get('subject') or f"Invoice {sale.invoice_number} from {AssemblySale.DEFAULT_COMPANY_NAME}").strip()
    custom_message = (request.POST.get('message') or '').strip()

    if not custom_message:
        status_text = "PAID in full" if sale.is_paid else f"due ({sale.get_payment_method_display})"
        custom_message = (
            f"Dear {sale.customer_name},\n\n"
            f"Please find attached your invoice {sale.invoice_number} for ${sale.total_amount:.2f} ({status_text}).\n\n"
            f"If you have any questions, please reach out to us at {AssemblySale.DEFAULT_COMPANY_EMAIL} or {AssemblySale.DEFAULT_COMPANY_PHONE}.\n\n"
            f"Thank you for your business!\n\n"
            f"{AssemblySale.DEFAULT_COMPANY_NAME}\n"
            f"{AssemblySale.DEFAULT_COMPANY_ADDRESS}\n"
        )

    # Ensure saved PDF is fresh
    rel_path, pdf_bytes = generate_and_save_invoice_pdf(sale, request=request)

    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'michael@granarywatch.com')
    try:
        email = EmailMessage(
            subject=subject,
            body=custom_message,
            from_email=from_email,
            to=[recipient],
        )

        pdf_filename = f"Invoice_{sale.invoice_number}.pdf"
        if pdf_bytes:
            email.attach(pdf_filename, pdf_bytes, 'application/pdf')
        elif sale.pdf_file and os.path.exists(sale.pdf_file.path):
            email.attach_file(sale.pdf_file.path)

        email.send(fail_silently=False)
        messages.success(
            request,
            f"Invoice {sale.invoice_number} was successfully emailed to {recipient} with the attached PDF!"
        )
    except Exception as exc:
        messages.warning(
            request,
            f"Email attempt to {recipient} failed with: {exc}. "
            f"(Once the email server for {from_email} is online, emails will be delivered automatically)."
        )

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('sale_detail', pk=sale.pk)


class AssemblySaleDeleteView(DeleteView):
    """
    Deletes an `AssemblySale` invoice and restores the sold assembly quantities back to `BOM.quantity_on_hand`
    if they were deducted.
    """
    model = AssemblySale
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('sale_list')

    def form_valid(self, form):
        sale = self.get_object()
        with transaction.atomic():
            if sale.stock_deducted:
                for item in sale.items.select_related('bom', 'part').all():
                    _restore_sale_item_stock(item)

            # Remove saved PDF file if it exists
            if sale.pdf_file:
                try:
                    if os.path.exists(sale.pdf_file.path):
                        os.remove(sale.pdf_file.path)
                except Exception:
                    pass

            messages.success(
                self.request,
                f"Invoice {sale.invoice_number} was deleted and finished assembly inventory was updated."
            )
            return super().form_valid(form)


def assembly_sale_pdf(request, pk):
    """
    Renders and streams a print-ready PDF invoice for `AssemblySale` using WeasyPrint.
    Also ensures the saved PDF exists on disk in media/invoices/.
    Supports `?download=1` for attachment download vs inline viewing.
    """
    sale = get_object_or_404(AssemblySale.objects.prefetch_related('items', 'items__bom'), pk=pk)
    rel_path, pdf_bytes = generate_and_save_invoice_pdf(sale, request=request)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if request.GET.get('download') == '1' else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="Invoice_{sale.invoice_number}.pdf"'
    return response


# ==============================================================================
# SALES QUOTES & ESTIMATES (Built from BOMs -> Accepted -> Invoice -> Paid)
# ==============================================================================

def generate_and_save_quote_pdf(quote, request=None):
    """
    Renders and saves the WeasyPrint PDF for a Quote into MEDIA_ROOT/quotes/.
    Returns (rel_path, pdf_bytes).
    """
    import weasyprint

    context = {
        'quote': quote,
        'items': list(quote.items.all()),
        'company_name': Quote.DEFAULT_COMPANY_NAME,
        'company_address': Quote.DEFAULT_COMPANY_ADDRESS,
        'company_phone': Quote.DEFAULT_COMPANY_PHONE,
        'company_email': Quote.DEFAULT_COMPANY_EMAIL,
        'logo_path': _get_company_logo_file_uri(),
        'generated_at': timezone.now(),
        'request': request,
    }

    base_url = request.build_absolute_uri('/') if request else f"file://{settings.BASE_DIR}/"
    html_content = render_to_string('core/quote_pdf.html', context)
    pdf_bytes = weasyprint.HTML(
        string=html_content,
        base_url=base_url
    ).write_pdf()

    quotes_dir = Path(settings.MEDIA_ROOT) / 'quotes'
    quotes_dir.mkdir(parents=True, exist_ok=True)
    filename = f"Quote_{quote.quote_number}.pdf"
    file_path = quotes_dir / filename
    with open(file_path, 'wb') as f:
        f.write(pdf_bytes)

    rel_path = f"quotes/{filename}"
    if quote.pdf_file.name != rel_path:
        quote.pdf_file.name = rel_path
        quote.save(update_fields=['pdf_file', 'updated_at'])

    return rel_path, pdf_bytes


class QuoteListView(ListView):
    """
    List and dashboard for Quotes / Estimates.
    Displays all quotes, filter by status and keyword search, summary metrics,
    and conversion links to invoices.
    """
    model = Quote
    template_name = 'core/quote_list.html'
    context_object_name = 'quotes'
    paginate_by = 25

    def get_queryset(self):
        qs = Quote.objects.prefetch_related('items', 'invoice').order_by('is_archived', '-quote_date', '-id')
        q = self.request.GET.get('q', '').strip()
        status_filter = self.request.GET.get('status', '').strip()
        show_archived = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')

        if not show_archived:
            qs = qs.filter(is_archived=False)

        if q:
            qs = qs.filter(
                Q(quote_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(customer_email__icontains=q) |
                Q(customer_phone__icontains=q) |
                Q(items__item_number__icontains=q) |
                Q(items__description__icontains=q)
            ).distinct()

        if status_filter:
            qs = qs.filter(status=status_filter)

        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        all_quotes = list(Quote.objects.prefetch_related('items', 'invoice').all())

        ctx['total_quotes_count'] = len(all_quotes)
        ctx['draft_quotes_count'] = sum(1 for q in all_quotes if q.status == 'DRAFT')
        ctx['sent_quotes_count'] = sum(1 for q in all_quotes if q.status == 'SENT')
        ctx['accepted_quotes_count'] = sum(1 for q in all_quotes if q.status == 'ACCEPTED')
        ctx['archived_count'] = sum(1 for q in all_quotes if q.is_archived)
        ctx['show_archived'] = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')
        ctx['total_quoted_amount'] = sum((q.total_amount for q in all_quotes), Decimal('0.00'))
        ctx['total_accepted_amount'] = sum((q.total_amount for q in all_quotes if q.status == 'ACCEPTED'), Decimal('0.00'))

        ctx['current_q'] = self.request.GET.get('q', '').strip()
        ctx['current_status'] = self.request.GET.get('status', '').strip()
        ctx['status_choices'] = Quote.STATUS_CHOICES
        ctx['next_quote_number'] = Quote.generate_next_quote_number()
        return ctx


class QuoteCreateView(CreateView):
    """
    Page to build a quote. Pulls assembly items and unit prices directly from BOMs,
    calculates totals live, and produces an invoice-styled quote.
    """
    model = Quote
    form_class = QuoteForm
    template_name = 'core/quote_form.html'

    def get_initial(self):
        initial = super().get_initial()
        initial['quote_number'] = Quote.generate_next_quote_number()
        initial['quote_date'] = timezone.now().date()
        initial['status'] = 'DRAFT'
        initial['customer_name'] = Quote.DEFAULT_COMPANY_NAME
        initial['customer_address'] = Quote.DEFAULT_COMPANY_ADDRESS
        initial['customer_phone'] = Quote.DEFAULT_COMPANY_PHONE
        initial['customer_email'] = Quote.DEFAULT_COMPANY_EMAIL
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        boms = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name'))
        built_assemblies = list(
            Assembly.objects.filter(status='BUILT', is_archived=False)
            .select_related('category', 'bom')
            .order_by('assembly_number')
        )
        ctx['assemblies'] = boms
        ctx['assembly_parts'] = _get_quotable_assembly_parts()
        ctx['built_assemblies'] = built_assemblies
        ctx['customers'] = Customer.objects.order_by('name')
        ctx['allowed_serial_options'], _ = _get_allowed_serial_options()
        ctx['next_quote_number'] = Quote.generate_next_quote_number()
        preselected_part_id = self.request.GET.get('part')
        if preselected_part_id and preselected_part_id.isdigit():
            ctx['preselected_part'] = next((p for p in ctx['assembly_parts'] if p.pk == int(preselected_part_id)), None)
        else:
            ctx['preselected_part'] = None
        preselected_bom_id = self.request.GET.get('bom')
        if preselected_bom_id and preselected_bom_id.isdigit():
            ctx['preselected_bom'] = next((b for b in boms if b.pk == int(preselected_bom_id)), None)
        else:
            ctx['preselected_bom'] = None
        preselected_asm_id = self.request.GET.get('assembly')
        if preselected_asm_id and preselected_asm_id.isdigit():
            ctx['preselected_assembly'] = next((a for a in built_assemblies if a.pk == int(preselected_asm_id)), None)
        else:
            ctx['preselected_assembly'] = None
        return ctx

    def form_valid(self, form):
        bom_ids = self.request.POST.getlist('item_bom[]') or self.request.POST.getlist('item_bom')
        item_numbers = self.request.POST.getlist('item_number[]') or self.request.POST.getlist('item_number')
        serial_numbers = self.request.POST.getlist('item_serial_number[]') or self.request.POST.getlist('item_serial_number')
        descriptions = self.request.POST.getlist('item_description[]') or self.request.POST.getlist('item_description')
        quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
        unit_prices = self.request.POST.getlist('item_unit_price[]') or self.request.POST.getlist('item_unit_price')

        _, allowed_serials = _get_allowed_serial_options()
        row_count = max(len(bom_ids), len(item_numbers), len(descriptions))
        parsed_rows = []
        for i in range(row_count):
            b_id_str = str(bom_ids[i]).strip() if i < len(bom_ids) and bom_ids[i] else ''
            i_num = str(item_numbers[i]).strip() if i < len(item_numbers) and item_numbers[i] else ''
            i_serial = str(serial_numbers[i]).strip() if i < len(serial_numbers) and serial_numbers[i] else ''
            i_desc = str(descriptions[i]).strip() if i < len(descriptions) and descriptions[i] else ''

            if i_serial and i_serial not in allowed_serials:
                messages.error(self.request, f"Serial number '{i_serial}' does not exist on any Kit or Assembly. Please choose an existing serial number or leave it blank.")
                return self.form_invalid(form)

            bom_obj = None
            if b_id_str.isdigit():
                bom_obj = BOM.objects.filter(pk=int(b_id_str)).first()

            if not bom_obj and not i_num and not i_desc:
                continue

            try:
                qty = int(quantities[i]) if i < len(quantities) and str(quantities[i]).strip() else 1
                if qty <= 0:
                    continue
            except (ValueError, TypeError):
                qty = 1

            u_price = None
            if i < len(unit_prices) and str(unit_prices[i]).strip():
                try:
                    u_price = Decimal(str(unit_prices[i]).strip())
                except (InvalidOperation, ValueError):
                    u_price = None

            if bom_obj:
                if not i_num:
                    i_num = bom_obj.assembly_number or BOM.generate_next_assembly_number(exclude_pk=bom_obj.pk)
                if not i_desc:
                    i_desc = f"{bom_obj.name}" + (f" — {bom_obj.description}" if bom_obj.description else "")
                if u_price is None:
                    u_price = bom_obj.sell_price_for_quote

            if u_price is None:
                u_price = Decimal('0.00')

            parsed_rows.append({
                'bom': bom_obj,
                'item_number': i_num or '900-001',
                'serial_number': i_serial,
                'description': i_desc or 'Custom Item',
                'quantity': qty,
                'unit_price': u_price,
            })

        if not parsed_rows:
            messages.error(self.request, "Please select at least one Assembly or enter an item for the quote.")
            return self.form_invalid(form)

        with transaction.atomic():
            quote = form.save()
            self.object = quote

            for row in parsed_rows:
                QuoteItem.objects.create(
                    quote=quote,
                    bom=row['bom'],
                    item_number=row['item_number'],
                    serial_number=row['serial_number'],
                    description=row['description'],
                    quantity=row['quantity'],
                    unit_price=row['unit_price'],
                )

            try:
                generate_and_save_quote_pdf(quote, request=self.request)
            except Exception:
                pass

            messages.success(
                self.request,
                f"Quote {quote.quote_number} created successfully! You can send it to {quote.customer_name} or accept it to generate an invoice."
            )

        return redirect('quote_detail', pk=quote.pk)


class QuoteUpdateView(UpdateView):
    """
    Page to edit an existing Quote.
    """
    model = Quote
    form_class = QuoteForm
    template_name = 'core/quote_form.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        boms = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part').order_by('assembly_number', 'name'))
        ctx['assemblies'] = boms
        ctx['assembly_parts'] = _get_quotable_assembly_parts()
        ctx['built_assemblies'] = list(
            Assembly.objects.filter(status='BUILT', is_archived=False)
            .select_related('category', 'bom')
            .order_by('assembly_number')
        )
        ctx['customers'] = Customer.objects.order_by('name')
        existing_items = list(self.object.items.all())
        ctx['existing_items'] = existing_items
        ctx['allowed_serial_options'], _ = _get_allowed_serial_options(
            extra_serials=[it.serial_number for it in existing_items if it.serial_number]
        )
        ctx['next_quote_number'] = self.object.quote_number
        return ctx

    def form_valid(self, form):
        bom_ids = self.request.POST.getlist('item_bom[]') or self.request.POST.getlist('item_bom')
        item_numbers = self.request.POST.getlist('item_number[]') or self.request.POST.getlist('item_number')
        serial_numbers = self.request.POST.getlist('item_serial_number[]') or self.request.POST.getlist('item_serial_number')
        descriptions = self.request.POST.getlist('item_description[]') or self.request.POST.getlist('item_description')
        quantities = self.request.POST.getlist('item_quantity[]') or self.request.POST.getlist('item_quantity')
        unit_prices = self.request.POST.getlist('item_unit_price[]') or self.request.POST.getlist('item_unit_price')

        _, allowed_serials = _get_allowed_serial_options(
            extra_serials=[it.serial_number for it in self.object.items.all() if it.serial_number]
        )
        row_count = max(len(bom_ids), len(item_numbers), len(descriptions))
        parsed_rows = []
        for i in range(row_count):
            b_id_str = str(bom_ids[i]).strip() if i < len(bom_ids) and bom_ids[i] else ''
            i_num = str(item_numbers[i]).strip() if i < len(item_numbers) and item_numbers[i] else ''
            i_serial = str(serial_numbers[i]).strip() if i < len(serial_numbers) and serial_numbers[i] else ''
            i_desc = str(descriptions[i]).strip() if i < len(descriptions) and descriptions[i] else ''

            if i_serial and i_serial not in allowed_serials:
                messages.error(self.request, f"Serial number '{i_serial}' does not exist on any Kit or Assembly. Please choose an existing serial number or leave it blank.")
                return self.form_invalid(form)

            bom_obj = None
            if b_id_str.isdigit():
                bom_obj = BOM.objects.filter(pk=int(b_id_str)).first()

            if not bom_obj and not i_num and not i_desc:
                continue

            try:
                qty = int(quantities[i]) if i < len(quantities) and str(quantities[i]).strip() else 1
                if qty <= 0:
                    continue
            except (ValueError, TypeError):
                qty = 1

            u_price = None
            if i < len(unit_prices) and str(unit_prices[i]).strip():
                try:
                    u_price = Decimal(str(unit_prices[i]).strip())
                except (InvalidOperation, ValueError):
                    u_price = None

            if bom_obj:
                if not i_num:
                    i_num = bom_obj.assembly_number or BOM.generate_next_assembly_number(exclude_pk=bom_obj.pk)
                if not i_desc:
                    i_desc = f"{bom_obj.name}" + (f" — {bom_obj.description}" if bom_obj.description else "")
                if u_price is None:
                    u_price = bom_obj.sell_price_for_quote

            if u_price is None:
                u_price = Decimal('0.00')

            parsed_rows.append({
                'bom': bom_obj,
                'item_number': i_num or '900-001',
                'serial_number': i_serial,
                'description': i_desc or 'Custom Item',
                'quantity': qty,
                'unit_price': u_price,
            })

        if not parsed_rows:
            messages.error(self.request, "Please enter at least one item on the quote.")
            return self.form_invalid(form)

        with transaction.atomic():
            old_quote = Quote.objects.get(pk=self.object.pk)
            old_status = old_quote.status
            old_revision = old_quote.revision or 1
            old_items_snapshot = [
                (item.bom_id, item.item_number, item.serial_number, item.description, item.quantity, item.unit_price)
                for item in old_quote.items.all()
            ]
            new_items_snapshot = [
                (row['bom'].pk if row['bom'] else None, row['item_number'], row['serial_number'], row['description'], row['quantity'], row['unit_price'])
                for row in parsed_rows
            ]
            items_changed = (old_items_snapshot != new_items_snapshot)

            quote = form.save()
            quote.items.all().delete()
            for row in parsed_rows:
                QuoteItem.objects.create(
                    quote=quote,
                    bom=row['bom'],
                    item_number=row['item_number'],
                    serial_number=row['serial_number'],
                    description=row['description'],
                    quantity=row['quantity'],
                    unit_price=row['unit_price'],
                )

            if old_status not in ['ACCEPTED', 'DECLINED'] and quote.status not in ['ACCEPTED', 'DECLINED'] and (form.has_changed() or items_changed):
                quote.revision = old_revision + 1
                quote.save(update_fields=['revision', 'updated_at'])

            try:
                generate_and_save_quote_pdf(quote, request=self.request)
            except Exception:
                pass

            messages.success(self.request, f"Quote {quote.quote_number} (Rev {quote.revision}) updated successfully!")

        return redirect('quote_detail', pk=quote.pk)


class QuoteDetailView(ArticleContextMixin, DetailView):
    """
    Displays the printable / PDF-ready Quote reference card styled identically to an Invoice.
    Shows quote metadata, customer block, line items with BOM pricing, subtotal, grand total,
    accept action (to convert to invoice), and email sending modal.
    """
    model = Quote
    template_name = 'core/quote_detail.html'
    context_object_name = 'quote'
    article_link_param = 'quote'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['items'] = list(self.object.items.select_related('bom').all())
        ctx['company_name'] = Quote.DEFAULT_COMPANY_NAME
        ctx['company_address'] = Quote.DEFAULT_COMPANY_ADDRESS
        ctx['company_phone'] = Quote.DEFAULT_COMPANY_PHONE
        ctx['company_email'] = Quote.DEFAULT_COMPANY_EMAIL
        ctx['invoice'] = self.object.invoice
        return ctx


def quote_accept(request, pk):
    """
    Accepts a Quote and converts it into an AssemblySale Invoice:
    - Generates sequential invoice number
    - Copies all customer info, terms, and line items
    - Sets quote status to ACCEPTED and links quote.invoice
    - Generates invoice PDF
    - Redirects to the invoice detail page ready to send out and eventually close when paid.
    """
    if request.method != 'POST':
        return redirect('quote_detail', pk=pk)

    quote = get_object_or_404(Quote.objects.prefetch_related('items'), pk=pk)

    if quote.invoice:
        messages.info(request, f"Quote {quote.quote_number} was already converted to Invoice {quote.invoice.invoice_number}.")
        return redirect('sale_detail', pk=quote.invoice.pk)

    sale = quote.convert_to_invoice(request=request)
    try:
        generate_and_save_invoice_pdf(sale, request=request)
    except Exception:
        pass
    try:
        generate_and_save_quote_pdf(quote, request=request)
    except Exception:
        pass

    messages.success(
        request,
        f"Quote {quote.quote_number} ACCEPTED! Invoice {sale.invoice_number} has been created (Status: Unpaid / Open). "
        f"You can now send this invoice out to {sale.customer_name}. Once payment is received, mark it paid to close the invoice and deduct stock."
    )
    return redirect('sale_detail', pk=sale.pk)


def quote_send_email(request, pk):
    """
    POST action to send the quote PDF via email to the customer.
    """
    if request.method != 'POST':
        return redirect('quote_detail', pk=pk)

    quote = get_object_or_404(Quote.objects.prefetch_related('items'), pk=pk)
    recipient = (request.POST.get('recipient') or quote.customer_email or Quote.DEFAULT_COMPANY_EMAIL).strip()
    subject = (request.POST.get('subject') or f"Quote {quote.quote_number} from {Quote.DEFAULT_COMPANY_NAME}").strip()
    message_body = (request.POST.get('body') or "").strip()

    if not message_body:
        message_body = (
            f"Dear {quote.customer_name},\n\n"
            f"Please find attached your quote {quote.quote_number} for ${quote.total_amount:.2f}.\n\n"
            f"If you have any questions or would like to proceed, please reach out to us at {Quote.DEFAULT_COMPANY_EMAIL} or {Quote.DEFAULT_COMPANY_PHONE}.\n\n"
            f"{Quote.DEFAULT_COMPANY_NAME}\n"
            f"{Quote.DEFAULT_COMPANY_ADDRESS}\n"
        )

    try:
        rel_path, pdf_bytes = generate_and_save_quote_pdf(quote, request=request)
    except Exception:
        pdf_bytes = None

    try:
        email = EmailMessage(
            subject=subject,
            body=message_body,
            from_email=settings.DEFAULT_FROM_EMAIL or Quote.DEFAULT_COMPANY_EMAIL,
            to=[recipient],
        )
        if pdf_bytes:
            pdf_filename = f"Quote_{quote.quote_number}.pdf"
            email.attach(pdf_filename, pdf_bytes, 'application/pdf')
        elif quote.pdf_file and os.path.exists(quote.pdf_file.path):
            email.attach_file(quote.pdf_file.path)

        email.send(fail_silently=False)

        if quote.status == 'DRAFT':
            quote.status = 'SENT'
            quote.save(update_fields=['status', 'updated_at'])

        messages.success(
            request,
            f"Quote {quote.quote_number} was successfully emailed to {recipient} with the attached PDF!"
        )
    except Exception as e:
        messages.warning(
            request,
            f"Quote PDF was generated and saved to media/quotes/, but could not send email via SMTP server: {e}"
        )

    return redirect('quote_detail', pk=quote.pk)


def quote_pdf(request, pk):
    """
    Renders and streams a print-ready PDF for `Quote` using WeasyPrint.
    Supports `?download=1` for attachment download vs inline viewing.
    """
    quote = get_object_or_404(Quote.objects.prefetch_related('items'), pk=pk)
    rel_path, pdf_bytes = generate_and_save_quote_pdf(quote, request=request)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if request.GET.get('download') == '1' else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="Quote_{quote.quote_number}.pdf"'
    return response


class QuoteDeleteView(DeleteView):
    """
    Deletes a Quote.
    """
    model = Quote
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('quote_list')

    def form_valid(self, form):
        quote = self.get_object()
        if quote.pdf_file:
            try:
                if os.path.exists(quote.pdf_file.path):
                    os.remove(quote.pdf_file.path)
            except Exception:
                pass
        messages.success(self.request, f"Quote {quote.quote_number} was deleted.")
        return super().form_valid(form)


# ==============================================================================
# KNOWLEDGE BASE: ARTICLES & TAGS VIEWS
# ==============================================================================

ARTICLE_PRELINK_MAP = {
    'part': ('parts', Part),
    'manufacturer': ('manufacturers', Manufacturer),
    'company': ('companies', Company),
    'category': ('categories', Category),
    'customer': ('customers', Customer),
    'location': ('locations', Location),
    'order': ('orders', Order),
    'bom': ('boms', BOM),
    'kit': ('kits', Kit),
    'assembly': ('assemblies', Assembly),
    'quote': ('quotes', Quote),
    'sale': ('sales', AssemblySale),
}


class ArticleListView(ListView):
    model = Article
    template_name = 'core/article_list.html'
    context_object_name = 'articles'
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        if request.GET.get('clear') or request.GET.get('reset'):
            request.session.pop('article_list_filters', None)
            return redirect('article_list')
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = resolve_persistent_filters(self.request, 'article_list_filters', ['q', 'type', 'tag'])
        qs = Article.objects.prefetch_related('tags', 'parts', 'manufacturers', 'companies', 'categories').all()
        q = filters['q']
        if q:
            qs = qs.filter(
                Q(title__icontains=q) |
                Q(summary__icontains=q) |
                Q(content__icontains=q) |
                Q(tags__name__icontains=q)
            ).distinct()
        if filters['type']:
            qs = qs.filter(article_type=filters['type'])
        if filters['tag']:
            qs = qs.filter(tags__slug=filters['tag'])
        return qs.order_by('-updated_at', 'title')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        filters = resolve_persistent_filters(self.request, 'article_list_filters', ['q', 'type', 'tag'])
        ctx['current_q'] = filters['q']
        ctx['current_type'] = filters['type']
        ctx['current_tag'] = filters['tag']
        ctx['article_types'] = Article.ARTICLE_TYPES
        ctx['all_tags'] = Tag.objects.filter(is_system=False).order_by('name')
        ctx['total_count'] = self.get_queryset().count()
        return ctx


class ArticleDetailView(DetailView):
    model = Article
    template_name = 'core/article_detail.html'
    context_object_name = 'article'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['tags'] = self.object.tags.filter(is_system=False).order_by('name')
        return ctx


class ArticleCreateView(CreateView):
    model = Article
    form_class = ArticleForm
    template_name = 'core/article_form.html'

    def get_initial(self):
        initial = super().get_initial()
        for param, (field_name, model_cls) in ARTICLE_PRELINK_MAP.items():
            pk = self.request.GET.get(param)
            if pk and str(pk).isdigit():
                obj = model_cls.objects.filter(pk=int(pk)).first()
                if obj:
                    initial[field_name] = [obj.pk]
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['next_url'] = self.request.GET.get('next') or self.request.POST.get('next', '')
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Article '{self.object.title}' was created successfully!")
        next_url = self.request.POST.get('next') or self.request.GET.get('next')
        if next_url and next_url.startswith('/'):
            return redirect(next_url)
        return response

    def get_success_url(self):
        return reverse('article_detail', args=[self.object.pk])


class ArticleUpdateView(UpdateView):
    model = Article
    form_class = ArticleForm
    template_name = 'core/article_form.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['next_url'] = self.request.GET.get('next') or self.request.POST.get('next', '')
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Article '{self.object.title}' was updated successfully!")
        next_url = self.request.POST.get('next') or self.request.GET.get('next')
        if next_url and next_url.startswith('/'):
            return redirect(next_url)
        return response

    def get_success_url(self):
        return reverse('article_detail', args=[self.object.pk])


class ArticleDeleteView(DeleteView):
    model = Article
    template_name = 'core/confirm_delete.html'
    success_url = reverse_lazy('article_list')

    def delete(self, request, *args, **kwargs):
        article = self.get_object()
        messages.success(request, f"Article '{article.title}' was deleted.")
        return super().delete(request, *args, **kwargs)


class TagListView(ListView):
    model = Tag
    template_name = 'core/tag_list.html'
    context_object_name = 'tags'

    def get_queryset(self):
        qs = Tag.objects.filter(is_system=False).annotate(
            articles_count=Count('articles', distinct=True),
            parts_count=Count('parts', distinct=True),
            manufacturers_count=Count('manufacturers', distinct=True),
            companies_count=Count('companies', distinct=True),
            categories_count=Count('categories', distinct=True),
            customers_count=Count('customers', distinct=True),
            locations_count=Count('locations', distinct=True),
            orders_count=Count('orders', distinct=True),
        )
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q))
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['current_q'] = (self.request.GET.get('q') or '').strip()
        return ctx


class TagDetailView(DetailView):
    model = Tag
    template_name = 'core/tag_detail.html'
    context_object_name = 'tag'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['articles'] = self.object.articles.prefetch_related('tags').all()
        ctx['parts'] = self.object.parts.select_related('category', 'company').all()
        ctx['manufacturers'] = self.object.manufacturers.all()
        ctx['companies'] = self.object.companies.all()
        ctx['categories'] = self.object.categories.all()
        ctx['customers'] = self.object.customers.all()
        ctx['locations'] = self.object.locations.all()
        ctx['orders'] = self.object.orders.select_related('supplier').all()
        return ctx


class TagCreateView(CreateView):
    model = Tag
    form_class = TagForm
    template_name = 'core/tag_form.html'
    success_url = reverse_lazy('tag_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Tag '{self.object.name}' was created successfully!")
        return response


class TagUpdateView(UpdateView):
    model = Tag
    form_class = TagForm
    template_name = 'core/tag_form.html'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'
    success_url = reverse_lazy('tag_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Tag '{self.object.name}' was updated successfully!")
        return response


class TagDeleteView(DeleteView):
    model = Tag
    template_name = 'core/confirm_delete.html'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'
    success_url = reverse_lazy('tag_list')

    def delete(self, request, *args, **kwargs):
        tag = self.get_object()
        messages.success(request, f"Tag '{tag.name}' was deleted.")
        return super().delete(request, *args, **kwargs)


def attach_article_to_entity(request, model_name, pk):
    """
    Inline drop-zone / quick-attach endpoint for any taggable entity (Order, Part,
    Manufacturer, Company, Category, Customer, Location).
    Creates a new Article (or links an existing one) and automatically attaches
    the entity's hidden internal system Tag (`is_system=True`) behind the scenes.
    """
    entry = ARTICLE_PRELINK_MAP.get(model_name)
    if not entry:
        return redirect('home')
    m2m_field, model_cls = entry
    obj = get_object_or_404(model_cls, pk=pk)
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or '/'

    if request.method == 'POST':
        sys_tag = Tag.get_or_create_system_tag(obj)
        existing_id = (request.POST.get('existing_article_id') or '').strip()

        if existing_id and existing_id.isdigit():
            article = get_object_or_404(Article, pk=int(existing_id))
            article.tags.add(sys_tag)
            getattr(article, m2m_field).add(obj)
            _cross_tag_article(article, obj)
            messages.success(request, f"Linked '{article.title}' to this record.")
            return redirect(next_url)

        uploaded_file = request.FILES.get('file')
        external_url = (request.POST.get('external_url') or '').strip()
        summary = (request.POST.get('summary') or '').strip()
        title = (request.POST.get('title') or '').strip()
        article_type = (request.POST.get('article_type') or 'other').strip()

        if not title:
            if uploaded_file:
                title = uploaded_file.name
            elif external_url:
                title = external_url[:180]
            else:
                messages.error(request, "Please drop/select a file, enter a URL, or provide a title.")
                return redirect(next_url)

        article = Article.objects.create(
            title=title[:200],
            article_type=article_type,
            summary=summary[:300],
            file=uploaded_file,
            external_url=external_url,
        )
        article.tags.add(sys_tag)
        getattr(article, m2m_field).add(obj)
        _cross_tag_article(article, obj)
        messages.success(request, f"Attached '{article.title}'.")

    return redirect(next_url)


def detach_article_from_entity(request, model_name, pk, article_id):
    """
    Unlinks an Article from an entity by removing both the entity's hidden
    system Tag and M2M relation (without deleting the Article itself).
    """
    entry = ARTICLE_PRELINK_MAP.get(model_name)
    if not entry:
        return redirect('home')
    m2m_field, model_cls = entry
    obj = get_object_or_404(model_cls, pk=pk)
    article = get_object_or_404(Article, pk=article_id)
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or '/'

    if request.method == 'POST':
        sys_slug = f"sys-{obj._meta.model_name}-{obj.pk}"
        sys_tag = Tag.objects.filter(slug=sys_slug).first()
        if sys_tag:
            article.tags.remove(sys_tag)
        getattr(article, m2m_field).remove(obj)
        messages.success(request, f"Unlinked '{article.title}'.")

    return redirect(next_url)


# ==============================================================================
# KITS (920 SERIES — PICKED FROM BOMS)
# ==============================================================================

class KitListView(ListView):
    model = Kit
    template_name = 'core/kit_list.html'
    context_object_name = 'kits'

    def get_queryset(self):
        qs = Kit.objects.select_related('bom', 'part', 'category').prefetch_related('kit_items', 'bom__items').all()
        status = (self.request.GET.get('status') or '').strip()
        if status:
            qs = qs.filter(status=status)
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(kit_number__icontains=q) |
                Q(serial_number__icontains=q) |
                Q(bom__name__icontains=q) |
                Q(bom__assembly_number__icontains=q)
            )
        return qs.order_by('-created_at', 'kit_number')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['current_status'] = (self.request.GET.get('status') or '').strip()
        ctx['current_q'] = (self.request.GET.get('q') or '').strip()
        boms = list(BOM.objects.filter(is_archived=False).prefetch_related('items__part__location', 'sub_assemblies__sub_assembly').order_by('assembly_number', 'name'))
        ctx['boms'] = boms
        boms_data = {}
        for b in boms:
            rows = [
                {
                    'is_sub_assembly': False,
                    'bom_item_id': bi.pk,
                    'part_id': bi.part_id,
                    'part_number': bi.part.part_number,
                    'part_name': bi.part.name or bi.part.description or bi.part.part_number,
                    'reference': bi.reference or '',
                    'location': bi.part.location.name if bi.part.location else '—',
                    'required': bi.quantity or 1,
                    'on_hand': bi.part.quantity_on_hand or 0,
                    'available': max(0, (bi.part.quantity_on_hand or 0) - (bi.part.quantity_committed or 0)),
                }
                for bi in b.items.all()
            ]
            for sa in b.sub_assemblies.all():
                sb = sa.sub_assembly
                rows.append({
                    'is_sub_assembly': True,
                    'sub_bom_id': sb.pk,
                    'part_number': sb.assembly_number or f"ASM-{sb.pk}",
                    'part_name': sb.name,
                    'reference': '',
                    'location': 'Assemblies',
                    'required': sa.quantity or 1,
                    'on_hand': sb.quantity_on_hand or 0,
                    'available': sb.quantity_available,
                })
            boms_data[str(b.pk)] = rows
        ctx['boms_json'] = json.dumps(boms_data)
        catalog_parts = list(
            Part.objects.select_related('location', 'category')
            .exclude(category__prefix__startswith='92')
            .order_by('part_number', 'name')
        )
        ctx['all_parts_json'] = json.dumps([
            {
                'part_id': p.pk,
                'part_number': p.part_number,
                'part_name': p.name or p.description or p.part_number,
                'location': p.location.name if p.location else '—',
                'available': max(0, (p.quantity_on_hand or 0) - (p.quantity_committed or 0)),
            }
            for p in catalog_parts
        ])
        ctx['kit_categories'] = Category.objects.filter(prefix__startswith='92').order_by('prefix', 'name')
        ctx['next_kit_number'] = Kit.generate_next_kit_number()
        pre_bom = self.request.GET.get('bom')
        ctx['preselected_bom_id'] = int(pre_bom) if pre_bom and pre_bom.isdigit() else None
        return ctx


class KitDetailView(ArticleContextMixin, DetailView):
    model = Kit
    template_name = 'core/kit_detail.html'
    context_object_name = 'kit'
    article_link_param = 'kit'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        kit_items = list(self.object.kit_items.select_related('part', 'part__location', 'part__company').all())
        if not kit_items:
            # Backfill KitItem rows for legacy kits created before partial-picking support
            for bi in self.object.bom.items.select_related('part', 'part__location', 'part__company').all():
                ki = KitItem.objects.create(
                    kit=self.object,
                    part=bi.part,
                    quantity_required=bi.quantity or 1,
                    quantity_picked=bi.quantity or 1,
                    reference=bi.reference or '',
                )
                kit_items.append(ki)
        for ki in kit_items:
            ki.part_bin_available = max(0, (ki.part.quantity_on_hand or 0) - (ki.part.quantity_committed or 0))
        ctx['kit_items'] = kit_items
        ctx['items'] = kit_items
        ctx['catalog_parts'] = list(
            Part.objects.select_related('location', 'category')
            .exclude(category__prefix__startswith='92')
            .order_by('part_number', 'name')
        )
        return ctx


def kit_pick_create(request):
    """
    POST action to pick a new Kit (920-xxx) from a BoM recipe.
    Supports interactive partial picking — including adding extra parts,
    removing BoM parts, and substituting parts — while strictly capping every
    picked quantity to uncommitted on-hand stock (0 if none available).
    """
    if request.method != 'POST':
        return redirect('kit_list')

    bom_id = (request.POST.get('bom') or '').strip()
    if not bom_id.isdigit():
        messages.error(request, "Please select a BoM to pick a kit from.")
        return redirect('kit_list')

    bom = get_object_or_404(BOM, pk=int(bom_id))
    bom_items = list(bom.items.select_related('part').all())
    bom_subs = list(bom.sub_assemblies.select_related('sub_assembly').all())
    if not bom_items and not bom_subs:
        messages.error(request, f"Assembly '{bom.name}' has no component parts or sub-assemblies in its BoM.")
        return redirect('kit_list')

    cat_id = (request.POST.get('category') or '').strip()
    kit_category = Category.objects.filter(pk=int(cat_id)).first() if cat_id.isdigit() else None
    if not kit_category and bom.category and bom.category.prefix and bom.category.prefix.startswith('91') and len(bom.category.prefix) == 3:
        mirrored_prefix = '92' + bom.category.prefix[2]
        kit_category = Category.objects.filter(prefix=mirrored_prefix).first()
    if not kit_category:
        kit_category = Category.objects.filter(prefix='920').first()

    kit_prefix = f"{kit_category.prefix}-" if (kit_category and kit_category.prefix) else "920-"
    try:
        kit_quantity = int((request.POST.get('kit_quantity') or '1').strip())
    except (ValueError, TypeError):
        kit_quantity = 1
    kit_quantity = max(1, min(50, kit_quantity))

    posted_kit_number = (request.POST.get('kit_number') or '').strip()
    kit_number = posted_kit_number or bom.get_canonical_kit_number(kit_category=kit_category)

    interactive_mode = (request.POST.get('interactive_pick') == '1') or bool(request.POST.getlist('item_part_id[]'))

    rows_to_create = []
    if interactive_mode:
        part_ids = request.POST.getlist('item_part_id[]')
        bi_ids = request.POST.getlist('item_bom_item_id[]')
        req_qtys = request.POST.getlist('item_qty_required[]')
        pick_qtys = request.POST.getlist('item_qty_picked[]')
        refs = request.POST.getlist('item_reference[]')
        bom_item_map = {bi.pk: bi for bi in bom_items}

        for idx, pid_str in enumerate(part_ids):
            if not str(pid_str).strip().isdigit():
                continue
            part = Part.objects.filter(pk=int(str(pid_str).strip())).first()
            if not part:
                continue
            bi_obj = None
            if idx < len(bi_ids) and str(bi_ids[idx]).strip().isdigit():
                bi_obj = bom_item_map.get(int(str(bi_ids[idx]).strip()))

            if idx < len(req_qtys) and str(req_qtys[idx]).strip() != '':
                try:
                    req = max(1, int(str(req_qtys[idx]).strip()))
                except (ValueError, TypeError):
                    req = (bi_obj.quantity if bi_obj else 1) or 1
            else:
                req = (bi_obj.quantity if bi_obj else 1) or 1

            try:
                requested = max(0, int(str(pick_qtys[idx]).strip())) if idx < len(pick_qtys) and str(pick_qtys[idx]).strip() != '' else 0
            except (ValueError, TypeError):
                requested = 0

            ref = (refs[idx].strip() if idx < len(refs) and refs[idx] is not None else (bi_obj.reference if bi_obj else '')) or ''
            rows_to_create.append((part, req, requested, ref))
    else:
        for bi in bom_items:
            req = bi.quantity or 1
            rows_to_create.append((bi.part, req, req, bi.reference or ''))

    created_kits = []
    grand_req = 0
    grand_picked = 0
    with transaction.atomic():
        for i in range(kit_quantity):
            kit = Kit.objects.create(
                kit_number=kit_number,
                bom=bom,
                bom_revision=bom.revision,
                category=kit_category,
                status='PICKED',
            )
            created_kits.append(kit)

            for part, req, requested, ref in rows_to_create:
                part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
                available = max(0, (part.quantity_on_hand or 0) - (part.quantity_committed or 0))
                picked = min(max(0, requested), available)

                KitItem.objects.create(
                    kit=kit,
                    part=part,
                    quantity_required=req,
                    quantity_picked=picked,
                    reference=ref,
                )
                grand_req += req
                grand_picked += picked

                if picked > 0:
                    part.quantity_committed = (part.quantity_committed or 0) + picked
                    part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                    part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

            for sa in bom_subs:
                sub_bom = sa.sub_assembly
                sub_bom.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed'])
                sub_req = sa.quantity or 1
                sub_avail = max(0, (sub_bom.quantity_on_hand or 0) - (sub_bom.quantity_committed or 0))
                sub_picked = min(sub_req, sub_avail)
                KitSubAssembly.objects.create(
                    kit=kit,
                    sub_assembly=sub_bom,
                    quantity_required=sub_req,
                    quantity_picked=sub_picked,
                )
                grand_req += sub_req
                grand_picked += sub_picked
                if sub_picked > 0:
                    sub_bom.quantity_committed = (sub_bom.quantity_committed or 0) + sub_picked
                    BOM.objects.filter(pk=sub_bom.pk).update(quantity_committed=sub_bom.quantity_committed)

            if i == 0:
                _attach_entity_form_document(request, kit, 'kits', default_type='sop')

    if len(created_kits) == 1:
        kit = created_kits[0]
        if grand_picked < grand_req:
            messages.warning(
                request,
                f"Picked Kit {kit.kit_number} with available stock only ({grand_picked}/{grand_req} picked). "
                f"Short parts were set to 0 and can be updated on this page as they arrive."
            )
        else:
            messages.success(
                request,
                f"Picked Kit {kit.kit_number} from '{bom.name}' (Rev {bom.revision}) and committed component parts."
            )
        return redirect('kit_detail', pk=kit.pk)

    kit_nums_str = ", ".join(k.kit_number for k in created_kits)
    if grand_picked < grand_req:
        messages.warning(
            request,
            f"Picked {len(created_kits)} kits ({kit_nums_str}) from '{bom.name}' with available stock only "
            f"({grand_picked}/{grand_req} total parts picked). Short parts can be updated on each kit as stock arrives."
        )
    else:
        messages.success(
            request,
            f"Picked {len(created_kits)} kits ({kit_nums_str}) from '{bom.name}' (Rev {bom.revision}) and committed component parts."
        )
    return redirect('kit_list')


def kit_update_items(request, pk):
    """
    POST action on KitDetailView to update a Picked Kit's items:
    - Adjust picked quantities (capped strictly to uncommitted on-hand stock)
    - Substitute a part for another catalog part (releasing old commitment, committing new)
    - Remove a part from the kit (releasing its commitment)
    - Add a new part to the kit
    """
    kit = get_object_or_404(Kit.objects.prefetch_related('kit_items__part'), pk=pk)
    if request.method != 'POST':
        return redirect('kit_detail', pk=kit.pk)

    if kit.status != 'PICKED':
        messages.error(request, f"Kit {kit.kit_number} is {kit.get_status_display()} and cannot be modified.")
        return redirect('kit_detail', pk=kit.pk)

    with transaction.atomic():
        for ki in kit.kit_items.select_related('part').all():
            # 1. Remove part from kit
            if request.POST.get(f'remove_{ki.pk}') == '1':
                old_picked = ki.quantity_picked or 0
                if old_picked > 0:
                    old_part = ki.part
                    old_part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
                    old_c = old_part.quantity_committed or 0
                    old_part.quantity_committed = max(0, old_c - min(old_c, old_picked))
                    old_part.quantity_availible = max(0, (old_part.quantity_on_hand or 0) - old_part.quantity_committed)
                    old_part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                ki.delete()
                continue

            # Optional updated required qty
            raw_req = request.POST.get(f'required_{ki.pk}')
            if raw_req is not None and str(raw_req).strip() != '':
                try:
                    ki.quantity_required = max(1, int(str(raw_req).strip()))
                except (ValueError, TypeError):
                    pass

            # Requested picked qty
            raw_qty = request.POST.get(f'picked_{ki.pk}')
            if raw_qty is not None and str(raw_qty).strip() != '':
                try:
                    requested_picked = max(0, int(str(raw_qty).strip()))
                except (ValueError, TypeError):
                    requested_picked = ki.quantity_picked or 0
            else:
                requested_picked = ki.quantity_picked or 0

            # 2. Substitute part if changed
            raw_part_id = (request.POST.get(f'part_{ki.pk}') or '').strip()
            new_part = None
            if raw_part_id.isdigit() and int(raw_part_id) != ki.part_id:
                new_part = Part.objects.filter(pk=int(raw_part_id)).first()

            if new_part:
                old_part = ki.part
                old_picked = ki.quantity_picked or 0
                if old_picked > 0:
                    old_part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
                    old_c = old_part.quantity_committed or 0
                    old_part.quantity_committed = max(0, old_c - min(old_c, old_picked))
                    old_part.quantity_availible = max(0, (old_part.quantity_on_hand or 0) - old_part.quantity_committed)
                    old_part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

                new_part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
                new_avail = max(0, (new_part.quantity_on_hand or 0) - (new_part.quantity_committed or 0))
                new_picked = min(requested_picked, new_avail)
                if new_picked > 0:
                    new_part.quantity_committed = (new_part.quantity_committed or 0) + new_picked
                    new_part.quantity_availible = max(0, (new_part.quantity_on_hand or 0) - new_part.quantity_committed)
                    new_part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

                ki.part = new_part
                ki.quantity_picked = new_picked
                ki.save(update_fields=['part', 'quantity_required', 'quantity_picked'])
            else:
                part = ki.part
                part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
                old_picked = ki.quantity_picked or 0
                available = max(0, (part.quantity_on_hand or 0) - (part.quantity_committed or 0))
                max_allowed = old_picked + available
                new_picked = min(requested_picked, max_allowed)
                delta = new_picked - old_picked
                if delta != 0:
                    part.quantity_committed = max(0, (part.quantity_committed or 0) + delta)
                    part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                    part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
                    ki.quantity_picked = new_picked
                ki.save(update_fields=['quantity_required', 'quantity_picked'])

        # 3. Add any new part(s) submitted
        add_part_ids = request.POST.getlist('add_part_id[]')
        add_reqs = request.POST.getlist('add_qty_required[]')
        add_picks = request.POST.getlist('add_qty_picked[]')
        add_refs = request.POST.getlist('add_reference[]')
        for idx, pid_str in enumerate(add_part_ids):
            if not str(pid_str).strip().isdigit():
                continue
            add_part = Part.objects.filter(pk=int(str(pid_str).strip())).first()
            if not add_part:
                continue
            try:
                req = max(1, int(str(add_reqs[idx]).strip())) if idx < len(add_reqs) and str(add_reqs[idx]).strip() else 1
            except (ValueError, TypeError):
                req = 1
            try:
                req_pick = max(0, int(str(add_picks[idx]).strip())) if idx < len(add_picks) and str(add_picks[idx]).strip() else 0
            except (ValueError, TypeError):
                req_pick = 0
            ref = (add_refs[idx].strip() if idx < len(add_refs) and add_refs[idx] else '')

            add_part.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible'])
            avail = max(0, (add_part.quantity_on_hand or 0) - (add_part.quantity_committed or 0))
            picked = min(req_pick, avail)
            KitItem.objects.create(
                kit=kit,
                part=add_part,
                quantity_required=req,
                quantity_picked=picked,
                reference=ref,
            )
            if picked > 0:
                add_part.quantity_committed = (add_part.quantity_committed or 0) + picked
                add_part.quantity_availible = max(0, (add_part.quantity_on_hand or 0) - add_part.quantity_committed)
                add_part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])

    messages.success(request, f"Updated Kit {kit.kit_number} parts and picked quantities.")
    return redirect('kit_detail', pk=kit.pk)


def kit_cancel_action(request, pk):
    """
    POST action to cancel/return a Picked Kit's actually picked parts back to uncommitted stock.
    """
    kit = get_object_or_404(Kit.objects.select_related('bom').prefetch_related('kit_items__part'), pk=pk)
    if request.method == 'POST' and kit.status == 'PICKED':
        with transaction.atomic():
            kitems = list(kit.kit_items.select_related('part').all())
            if kitems:
                for ki in kitems:
                    part = ki.part
                    picked = ki.quantity_picked or 0
                    if picked > 0:
                        old_c = part.quantity_committed or 0
                        part.quantity_committed = max(0, old_c - min(old_c, picked))
                        part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                        part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            else:
                for item in kit.bom.items.select_related('part').all():
                    part = item.part
                    req = item.quantity or 1
                    old_c = part.quantity_committed or 0
                    part.quantity_committed = max(0, old_c - min(old_c, req))
                    part.quantity_availible = max(0, (part.quantity_on_hand or 0) - part.quantity_committed)
                    part.save(update_fields=['quantity_committed', 'quantity_availible', 'updated_at'])
            for ksa in kit.kit_sub_assemblies.select_related('sub_assembly').all():
                if ksa.quantity_picked:
                    sb = ksa.sub_assembly
                    old_c = sb.quantity_committed or 0
                    new_c = max(0, old_c - min(old_c, ksa.quantity_picked))
                    BOM.objects.filter(pk=sb.pk).update(quantity_committed=new_c)
            kit.status = 'CANCELLED'
            kit.save(update_fields=['status', 'updated_at'])
        messages.success(request, f"Kit {kit.kit_number} cancelled and picked component parts returned to available stock.")
    return redirect('kit_detail', pk=kit.pk)


def kit_delete_action(request, pk):
    """
    POST action to delete a Kit once it has been built into an Assembly (or cancelled).
    Leaves the built Assembly and component inventory completely intact, and cleans up
    any orphaned 92x Kit catalog Part if no other kits reference it.
    """
    kit = get_object_or_404(Kit.objects.select_related('bom', 'part'), pk=pk)
    if request.method != 'POST':
        return redirect('kit_detail', pk=kit.pk)

    if kit.status == 'PICKED':
        messages.error(
            request,
            f"Kit {kit.kit_number} is still Picked / Active. Build it into an Assembly or Return to Stock before deleting."
        )
        return redirect('kit_detail', pk=kit.pk)

    kit_num = kit.kit_number
    part_id = kit.part_id
    with transaction.atomic():
        kit.kit_items.all().delete()
        kit.delete()
        if part_id:
            remaining_kits = Kit.objects.filter(part_id=part_id)
            if remaining_kits.exists():
                picked_cnt = remaining_kits.filter(status='PICKED').count()
                Part.objects.filter(pk=part_id).update(
                    quantity_on_hand=picked_cnt,
                    quantity_availible=picked_cnt,
                )
            elif not BOMItem.objects.filter(part_id=part_id).exists():
                Part.objects.filter(pk=part_id).delete()

    messages.success(request, f"Deleted Kit {kit_num}.")
    return redirect('kit_list')


# ==============================================================================
# ASSEMBLIES (930 SUB-ASSEMBLIES / 940 ASSEMBLIES / 950 FULL SYSTEMS)
# ==============================================================================

class AssemblyListView(ListView):
    model = Assembly
    template_name = 'core/assembly_list.html'
    context_object_name = 'assemblies'

    def get_queryset(self):
        show_archived = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')
        qs = Assembly.objects.select_related('kit', 'bom', 'part').all()
        if not show_archived:
            qs = qs.filter(is_archived=False)
        atype = (self.request.GET.get('type') or '').strip()
        if atype in ('930', '940', '950'):
            qs = qs.filter(assembly_type=atype)
        q = (self.request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(assembly_number__icontains=q) |
                Q(name__icontains=q) |
                Q(kit__kit_number__icontains=q)
            )
        return qs.order_by('-created_at', 'assembly_number')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        product_line = (self.request.GET.get('product_line') or '').strip()
        q = (self.request.GET.get('q') or '').strip()
        show_archived = self.request.GET.get('show_archived') in ('1', 'true', 'on', 'yes')
        ctx['current_product_line'] = product_line
        ctx['current_q'] = q
        ctx['show_archived'] = show_archived
        ctx['product_line_choices'] = BOM.PRODUCT_LINE_CHOICES

        base_boms = BOM.objects.prefetch_related('items', 'sub_assemblies', 'built_assemblies').all()
        ctx['archived_count'] = base_boms.filter(is_archived=True).count()
        boms_qs = base_boms if show_archived else base_boms.filter(is_archived=False)
        if product_line:
            boms_qs = boms_qs.filter(product_line=product_line)
        if q:
            boms_qs = boms_qs.filter(
                Q(assembly_number__icontains=q) |
                Q(name__icontains=q) |
                Q(description__icontains=q)
            )
        assembly_defs = list(boms_qs.order_by('is_archived', 'assembly_number', 'name'))
        bom_ids = [b.pk for b in assembly_defs]
        picked_counts = {}
        if bom_ids:
            for row in Kit.objects.filter(bom_id__in=bom_ids, status='PICKED').values('bom_id').annotate(c=Count('id')):
                picked_counts[row['bom_id']] = row['c']
        for b in assembly_defs:
            b.active_kits_count = picked_counts.get(b.pk, 0)
            b.built_units_list = [u for u in b.built_assemblies.all() if u.status == 'BUILT']
        ctx['assembly_defs'] = assembly_defs

        ctx['picked_kits'] = Kit.objects.filter(status='PICKED').select_related('bom', 'category').order_by('kit_number')
        pre_kit = self.request.GET.get('kit')
        ctx['preselected_kit_id'] = int(pre_kit) if pre_kit and pre_kit.isdigit() else None
        return ctx


class AssemblyDetailView(ArticleContextMixin, DetailView):
    model = Assembly
    template_name = 'core/assembly_detail.html'
    context_object_name = 'assembly'
    article_link_param = 'assembly'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if self.object.bom:
            ctx['items'] = self.object.bom.items.select_related('part', 'part__location').all()
        else:
            ctx['items'] = []
        ctx['full_system_categories'] = Category.objects.filter(prefix__startswith='95').order_by('prefix', 'name')
        ctx['subassembly_categories'] = Category.objects.filter(
            Q(prefix__startswith='93') | Q(prefix='945') | Q(prefix__lt='900')
        ).order_by(Length('prefix'), 'prefix', 'name')
        ctx['existing_subassembly_parts'] = Part.objects.select_related('category').filter(
            Q(category__prefix__startswith='93') | Q(category__prefix='945')
        ).order_by('part_number')
        return ctx


def part_toggle_archive_action(request, pk):
    """POST action to archive or unarchive an Assembly Part (930+) and its built unit records."""
    part = get_object_or_404(Part, pk=pk)
    if request.method == 'POST':
        part.is_archived = not part.is_archived
        part.save(update_fields=['is_archived', 'updated_at'])
        part.built_assembly_records.update(is_archived=part.is_archived)
        if part.is_archived:
            messages.success(request, f"Assembly '{part.part_number} - {part.name}' archived (hidden unless 'Show Archived' is checked).")
        else:
            messages.success(request, f"Assembly '{part.part_number} - {part.name}' restored from archive.")
    next_url = (request.POST.get('next') or '').strip()
    if next_url:
        return redirect(next_url)
    return redirect('part_detail', pk=part.pk)


def assembly_toggle_archive_action(request, pk):
    """POST action to archive or unarchive a built Assembly record."""
    asm = get_object_or_404(Assembly, pk=pk)
    if request.method == 'POST':
        asm.is_archived = not asm.is_archived
        asm.save(update_fields=['is_archived', 'updated_at'])
        if asm.is_archived:
            messages.success(request, f"Built Assembly '{asm.assembly_number}' archived.")
        else:
            messages.success(request, f"Built Assembly '{asm.assembly_number}' restored from archive.")
    next_url = (request.POST.get('next') or '').strip()
    if next_url:
        return redirect(next_url)
    return redirect('assembly_detail', pk=asm.pk)


def assembly_build_from_kit(request):
    """
    POST action to convert a Picked Kit (920-xxx) into a built Assembly
    (930 Sub-Assembly / 940-945 Assembly / 950-955 Full System), deducting all
    component parts from on-hand and committed inventory and assigning a new part number.
    """
    if request.method != 'POST':
        return redirect('assembly_list')

    kit_id = (request.POST.get('kit') or '').strip()
    if not kit_id.isdigit():
        messages.error(request, "Please select a picked Kit to convert into an Assembly.")
        return redirect('assembly_list')

    kit = get_object_or_404(Kit.objects.select_related('bom', 'bom__target_assembly_part', 'bom__target_assembly_part__category', 'category'), pk=int(kit_id))
    if kit.status != 'PICKED':
        messages.error(request, f"Kit {kit.kit_number} is {kit.get_status_display()} and cannot be built.")
        return redirect('assembly_list')

    cat_id = (request.POST.get('category') or '').strip()
    asm_category = Category.objects.filter(pk=int(cat_id)).first() if cat_id.isdigit() else None
    raw_assembly_type = (request.POST.get('assembly_type') or '').strip()
    assembly_type = raw_assembly_type or '940'
    target_part = kit.bom.target_assembly_part
    target_asm_num = (target_part.part_number if target_part else (kit.bom.target_assembly_number or '')).strip()
    target_prefix = target_asm_num.split('-')[0] if '-' in target_asm_num else ''

    if not asm_category and (not raw_assembly_type or raw_assembly_type == '940'):
        if target_part and target_part.category:
            asm_category = target_part.category
        elif target_prefix and target_prefix[:2] in ('93', '94', '95'):
            asm_category = Category.objects.filter(prefix=target_prefix).first()

    if asm_category and asm_category.prefix:
        num_prefix = asm_category.prefix
        assembly_type = num_prefix[:2] + '0' if num_prefix[:2] in ('93', '94', '95') else '940'
    else:
        if assembly_type not in ('930', '940', '950'):
            assembly_type = '940'
        num_prefix = assembly_type
        asm_category = Category.objects.filter(prefix=assembly_type).first()

    posted_asm_num = (request.POST.get('assembly_number') or '').strip()
    if posted_asm_num:
        assembly_number = posted_asm_num
    elif target_asm_num and (not target_prefix or target_prefix == num_prefix or num_prefix == '940'):
        assembly_number = target_asm_num
        if target_prefix and (not asm_category or asm_category.prefix == '940'):
            matched_cat = Category.objects.filter(prefix=target_prefix).first()
            if matched_cat:
                asm_category = matched_cat
                assembly_type = target_prefix[:2] + '0' if target_prefix[:2] in ('93', '94', '95') else '940'
    else:
        assembly_number = Assembly.generate_next_number(num_prefix)

    name = (request.POST.get('name') or '').strip() or (target_part.name if target_part else kit.bom.name)
    raw_price = (request.POST.get('sale_price') or '').strip()
    sale_price = None
    if raw_price:
        try:
            sale_price = Decimal(raw_price)
        except (InvalidOperation, ValueError):
            sale_price = target_part.sale_price if (target_part and target_part.sale_price is not None) else kit.bom.sale_price
    elif target_part and target_part.sale_price is not None:
        sale_price = target_part.sale_price
    elif kit.bom.sale_price is not None:
        sale_price = kit.bom.sale_price

    # Any built assembly can be assigned an optional serial number at build time
    serial_number = (request.POST.get('serial_number') or '').strip()
    shortages = []
    with transaction.atomic():
        kitems = list(kit.kit_items.select_related('part').all())
        if kitems:
            for ki in kitems:
                part = ki.part
                picked = ki.quantity_picked or 0
                if picked < (ki.quantity_required or 0):
                    shortages.append(f"{part.part_number} ({picked}/{ki.quantity_required})")
                if picked > 0:
                    old_oh = part.quantity_on_hand or 0
                    old_comm = part.quantity_committed or 0
                    part.quantity_on_hand = max(0, old_oh - picked)
                    part.quantity_committed = max(0, old_comm - min(old_comm, picked))
                    part.quantity_availible = max(0, part.quantity_on_hand - part.quantity_committed)
                    part.save(update_fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible', 'updated_at'])
        else:
            for item in kit.bom.items.select_related('part').all():
                part = item.part
                req = item.quantity or 1
                old_oh = part.quantity_on_hand or 0
                old_comm = part.quantity_committed or 0
                part.quantity_on_hand = max(0, old_oh - req)
                part.quantity_committed = max(0, old_comm - min(old_comm, req))
                part.quantity_availible = max(0, part.quantity_on_hand - part.quantity_committed)
                part.save(update_fields=['quantity_on_hand', 'quantity_committed', 'quantity_availible', 'updated_at'])

        # Deduct any nested Sub-Assemblies picked in this Kit
        for ksa in kit.kit_sub_assemblies.select_related('sub_assembly').all():
            sb = ksa.sub_assembly
            picked_sub = ksa.quantity_picked or 0
            if picked_sub < (ksa.quantity_required or 0):
                shortages.append(f"{sb.assembly_number} ({picked_sub}/{ksa.quantity_required})")
            if picked_sub > 0:
                sb.refresh_from_db(fields=['quantity_on_hand', 'quantity_committed'])
                new_oh = max(0, (sb.quantity_on_hand or 0) - picked_sub)
                new_comm = max(0, (sb.quantity_committed or 0) - min(sb.quantity_committed or 0, picked_sub))
                BOM.objects.filter(pk=sb.pk).update(quantity_on_hand=new_oh, quantity_committed=new_comm)
                sub_unit_ids = list(
                    Assembly.objects.filter(bom=sb, status='BUILT').order_by('id').values_list('id', flat=True)[:picked_sub]
                )
                if sub_unit_ids:
                    Assembly.objects.filter(pk__in=sub_unit_ids).update(status='CONSUMED')

        kit_num = kit.kit_number
        kit_bom = kit.bom

        assembly = Assembly.objects.create(
            assembly_type=assembly_type,
            category=asm_category,
            assembly_number=kit_bom.assembly_number or assembly_number,
            serial_number=serial_number,
            name=kit_bom.name,
            kit=None,
            bom=kit_bom,
            sale_price=kit_bom.sale_price if kit_bom.sale_price is not None else sale_price,
            status='BUILT',
        )

        # Automatically delete the Kit once built into an Assembly
        kit.kit_sub_assemblies.all().delete()
        kit.kit_items.all().delete()
        kit.delete()

    if shortages:
        messages.warning(
            request,
            f"Built Kit {kit_num} into {assembly.assembly_number} ({assembly.name}) and removed the kit. "
            f"Note: kit had partial picks for {', '.join(shortages)}."
        )
    else:
        messages.success(
            request,
            f"Built Kit {kit_num} into {assembly.assembly_number} ({assembly.name}), deducted parts from inventory, and removed the kit."
        )
    return redirect('assembly_detail', pk=assembly.pk)


def assembly_promote_to_full_system(request, pk):
    """
    POST action to promote a built 940-series Assembly in-place into a 950-series Full System
    (950/951/952/953/955) ready for sale — keeping 1 Kit -> 1 Assembly with no duplicate row.
    """
    asm = get_object_or_404(Assembly.objects.select_related('bom', 'category', 'part'), pk=pk)
    if request.method != 'POST' or asm.status != 'BUILT':
        return redirect('assembly_detail', pk=asm.pk)

    cat_id = (request.POST.get('category') or '').strip()
    target_cat = Category.objects.filter(pk=int(cat_id), prefix__startswith='95').first() if cat_id.isdigit() else None
    if not target_cat and asm.category and asm.category.prefix and asm.category.prefix.startswith('94') and len(asm.category.prefix) == 3:
        target_cat = Category.objects.filter(prefix='95' + asm.category.prefix[2]).first()
    if not target_cat:
        target_cat = Category.objects.filter(prefix='950').first()

    num_prefix = target_cat.prefix if (target_cat and target_cat.prefix) else '950'
    new_number = (request.POST.get('assembly_number') or '').strip()
    if not new_number:
        m = re.match(r'^\d{3}-(.+)$', asm.assembly_number or '')
        new_number = f"{num_prefix}-{m.group(1)}" if m else Assembly.generate_next_number(num_prefix)

    raw_price = (request.POST.get('sale_price') or '').strip()
    sale_price = asm.sale_price
    if raw_price:
        try:
            sale_price = Decimal(raw_price)
        except (InvalidOperation, ValueError):
            pass

    name = (request.POST.get('name') or '').strip() or asm.name
    old_number = asm.assembly_number

    with transaction.atomic():
        asm.assembly_type = '950'
        asm.category = target_cat
        asm.assembly_number = new_number
        asm.name = name
        asm.sale_price = sale_price
        asm.status = 'BUILT'
        asm.save()

    messages.success(
        request,
        f"Promoted {old_number} in-place to Full System {asm.assembly_number} (ready for sale)."
    )
    return redirect('assembly_detail', pk=asm.pk)


def assembly_convert_to_subassembly_part(request, pk):
    """
    POST action to convert a built Assembly back into a reusable Part (e.g. 930 Sub-Assembly
    or another part category) with +1 on-hand stock so it can be used inside another BoM, Kit, and Assembly.
    """
    source_asm = get_object_or_404(Assembly.objects.select_related('bom', 'category', 'part'), pk=pk)
    if request.method != 'POST' or source_asm.status != 'BUILT':
        return redirect('assembly_detail', pk=source_asm.pk)

    existing_part_id = (request.POST.get('existing_part_id') or '').strip()
    target_part = None

    with transaction.atomic():
        if existing_part_id.isdigit():
            target_part = get_object_or_404(Part, pk=int(existing_part_id))
            target_part.quantity_on_hand = (target_part.quantity_on_hand or 0) + 1
            target_part.quantity_availible = max(0, target_part.quantity_on_hand - (target_part.quantity_committed or 0))
            target_part.save(update_fields=['quantity_on_hand', 'quantity_availible', 'updated_at'])
        else:
            cat_id = (request.POST.get('category') or '').strip()
            target_cat = Category.objects.filter(pk=int(cat_id)).first() if cat_id.isdigit() else None
            if not target_cat:
                target_cat = Category.objects.filter(prefix='930').first()
            part_num = (request.POST.get('part_number') or '').strip()
            if not part_num and target_cat:
                part_num = Part.generate_next_part_number(target_cat)
            name = (request.POST.get('part_name') or '').strip() or source_asm.name
            target_part = Part.objects.create(
                part_number=part_num,
                name=name[:150],
                description=f"Sub-assembly converted from {source_asm.assembly_number}",
                category=target_cat,
                quantity_on_hand=1,
                quantity_availible=1,
                price_per=source_asm.sale_price,
                confirmed=True,
            )

        source_asm.status = 'CONSUMED'
        source_asm.converted_part = target_part
        source_asm.save()

    messages.success(
        request,
        f"Converted {source_asm.assembly_number} into reusable Part {target_part.part_number} (On-Hand: {target_part.quantity_on_hand}) for use in BoMs, Kits & Assemblies."
    )
    return redirect('part_detail', pk=target_part.pk)




