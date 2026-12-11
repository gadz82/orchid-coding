package main

import "fmt"

type Item struct {
	Name     string
	Price    int
	Quantity int
}

func Subtotal(item Item) int {
	return item.Price * item.Quantity
}

func Total(items []Item) int {
	sum := 0
	for _, item := range items {
		sum += Subtotal(item)
	}
	return sum
}

func main() {
	fmt.Println(Subtotal(Item{Name: "bulk", Price: 100, Quantity: 25}))
}
