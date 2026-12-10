from .permissions import is_chapify_admin


def chapify_roles(request):
    user = getattr(request, "user", None)
    context = {"is_chapify_admin": is_chapify_admin(user)}

    if user is not None and user.is_authenticated and not context["is_chapify_admin"]:
        from .organizations import user_organization

        organization = user_organization(user)
        context["customer_type"] = organization.name if organization else "Regular customer"

    return context
