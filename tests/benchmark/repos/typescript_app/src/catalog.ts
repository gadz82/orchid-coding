interface Sku {
  name: string;
  price: number;
  quantity: number;
}

function stockValue(items: Sku[]): number { return items.reduce((sum, item) => sum + item.price * item.quantity, 0); }

function capQuantity(item: Sku, limit: number): Sku { return { ...item, quantity: Math.min(item.quantity, limit) }; }

class Catalog {
  items: Sku[];

  constructor(items: Sku[]) {
    this.items = items;
  }

  value(): number {
    return this.items.reduce((sum, item) => sum + item.price * item.quantity, 0);
  }
}
