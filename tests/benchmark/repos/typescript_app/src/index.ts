export interface Product {
  name: string;
  price: number;
  quantity: number;
}

export function subtotal(product: Product): number {
  return product.price * product.quantity;
}

export function total(products: Product[]): number {
  return products.reduce((sum, product) => sum + subtotal(product), 0);
}
